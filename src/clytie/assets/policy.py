"""Two independent, irreversible web image expiry boundaries."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from clytie.plugin_host.snapshots import atomic_read, atomic_write, canonical

from .store import AssetError
from .upgrade import POLICY


def instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("web_time_invalid")
    return value.astimezone(timezone.utc)


def cutoff(now, days):
    if days is not None:
        try:
            return now - timedelta(days=days)
        except OverflowError:
            # Earlier than the earliest representable acquisition.
            return None
    return None


@dataclass(frozen=True)
class Term:
    days: int | None
    boundary: datetime | None = None

    def __post_init__(self):
        if self.days is not None and (type(self.days) is not int or self.days < 1):
            raise ValueError("web_term_invalid")

    def changed(self, now, days):
        limits = (self.boundary, cutoff(now, self.days), cutoff(now, days))
        return Term(days, max((v for v in limits if v is not None), default=None))

    def permits(self, at, now):
        return all(limit is None or at > limit for limit in (self.boundary, cutoff(now, self.days)))

    def dump(self):
        return dict(days=self.days, boundary=self.boundary.isoformat() if self.boundary else None)


@dataclass(frozen=True)
class Policy:
    image: Term
    material: Term

    def allows(self, acquired, finished, now):
        try:
            now = instant(now)
            return self.image.permits(instant(acquired), now) and self.material.permits(
                instant(finished), now
            )
        except (ValueError, TypeError, OverflowError):
            return False

    def active(self, row, now):
        finished = row.get("finished_at")
        return self.allows(row.get("web_images_acquired_at", finished), finished, now)

    def dump(self):
        return dict(image=self.image.dump(), material=self.material.dump())


def configured(config):
    return Policy(
        Term(config.get("web_image_cache", {}).get("retention_days", 7)),
        Term(config.get("ledger", {}).get("content_retention_days")),
    )


def read_policy(path):
    try:
        data = json.loads(atomic_read(path))
        if set(data) != {"image", "material"}:
            raise ValueError

        def parse(row):
            if set(row) != {"days", "boundary"}:
                raise ValueError
            return Term(
                row["days"], instant(row["boundary"]) if row["boundary"] is not None else None
            )

        policy = Policy(parse(data["image"]), parse(data["material"]))
        if policy.image.days is None or policy.image.days > 3_652_059:
            raise ValueError
        return policy
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise AssetError("web_policy_invalid") from exc


def activate(store, config):
    path = store._safe(POLICY)
    desired = configured(config)
    old = read_policy(path) if path.exists() else desired
    now = instant(store.clock.now())
    policy = Policy(
        old.image.changed(now, desired.image.days), old.material.changed(now, desired.material.days)
    )
    atomic_write(
        path,
        canonical(policy.dump()),
        retry_sharing=True,
    )
    store.web_policy = policy
    return policy


def current(agent):
    return getattr(agent.host.asset_store, "web_policy", None) or configured(agent.config)
