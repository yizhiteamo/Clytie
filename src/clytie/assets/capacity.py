"""Reserve only prospective web bytes. A journal survives thread cancellation."""

import hashlib
import json
import re
from dataclasses import replace
from uuid import uuid4

from clytie.backup.coordination import companion_coordinator
from clytie.plugin_host.snapshots import atomic_read, atomic_write, canonical, identifier
from clytie.sdk import AssetQuotaExceeded
from clytie.sdk.types import AssetRef

from .store import AssetError, AssetRegistration, AssetSnapshot, _regular


def entries(store):
    for path in store._safe("shared/assets/web-operations").glob("*.json"):
        path = store._safe(path.relative_to(store.home))
        _regular(path)
        op = json.loads(atomic_read(path))
        ref = AssetRef.model_validate(op["asset"])
        if path.stem != ref.asset_id or not re.fullmatch("[0-9a-f]{32}", op["pending"]):
            raise AssetError("web_operation_invalid")
        yield (
            path,
            identifier(op["cid"]),
            ref,
            store._safe(f"shared/assets/pending/{op['pending']}.pending"),
        )


def usage(store, snapshot):
    registered = {r.path for r in snapshot.registrations}
    other = {r.path for r in snapshot.registrations if r.web != "exclusive"}
    sizes = {r.path: r.size for r in snapshot.registrations if r.path not in other}
    for _, _, ref, _ in entries(store):
        key = f"shared/assets/objects/{ref.asset_id}"
        if key not in registered:
            sizes[key] = ref.size
    return sum(sizes.values())


def _register(store, cid, ref, active):
    with (
        companion_coordinator(store.home, cid, store.clock).commit(),
        store._lock("registry").commit(),
    ):
        snapshot = store.snapshot()
        rows = list(snapshot.registrations)
        old = next((r for r in rows if r.companion_id == cid and r.asset_id == ref.asset_id), None)
        if old is None:
            row = AssetRegistration(
                cid,
                ref.asset_id,
                ref.size,
                ref.media_type,
                ref.origin,
                f"shared/assets/objects/{ref.asset_id}",
                web="exclusive",
            )
            rows.append(row)
        else:
            row = old if old.web else replace(old, web="shared")
            rows[rows.index(old)] = row
        # A matching hash never confers someone else's access or sharing rights.
        candidate = AssetSnapshot(snapshot.revision, tuple(rows), 2)
        resolved = store.resolve(candidate, cid, ref.asset_id)
        if _regular(resolved.path).st_size != ref.size:
            raise AssetError("asset_corrupt")
        if active:
            active()
        if row != old or snapshot.format != 2:
            store._save(rows, version=2)
        return row.ref()


def publish(store, cid, data, media_type, origin, active):
    ref = AssetRef(
        asset_id=hashlib.sha256(data).hexdigest(),
        size=len(data),
        media_type=media_type,
        origin=origin,
    )
    aid = ref.asset_id
    target = store._safe(f"shared/assets/objects/{aid}")
    op = store._safe(f"shared/assets/web-operations/{aid}.json")
    with store._lock(f"web-{aid}").commit():
        name = uuid4().hex
        pending = store._safe(f"shared/assets/pending/{name}.pending")
        with store._lock("registry").commit():
            if active:
                active()
            snapshot = store.snapshot()
            if op.exists():
                raise AssetError("web_recovery_required")
            existing = next(
                (r for r in snapshot.registrations if r.asset_id == aid and r.companion_id == cid),
                None,
            )
            if existing:
                resolved = store.resolve(snapshot, cid, aid)
            else:
                known = any(
                    r.path == f"shared/assets/objects/{aid}" for r in snapshot.registrations
                )
                if not known and usage(store, snapshot) + ref.size > store.max_web_bytes:
                    raise AssetQuotaExceeded()
                if not known and target.exists():
                    # An unregistered legacy file cannot become deletable by hash alone.
                    raise AssetError("asset_source_unverified")
                atomic_write(
                    op, canonical(dict(cid=cid, asset=ref.model_dump(mode="json"), pending=name))
                )
        if existing:
            store.verify_resolved(resolved)
            return _register(store, cid, ref, active)
        try:
            store._publish(data, ref, pending_name=name)
            # Even an interrupted call must leave bytes restricted and accounted.
            result = _register(store, cid, ref, None)
        except BaseException:
            if not target.exists() and not pending.exists():
                with store._lock("registry").commit():
                    op.unlink(missing_ok=True)
            raise
        with store._lock("registry").commit():
            op.unlink()
        if active:
            active()
        return result


def recover(store):
    """Reconcile only incomplete operations before admitting further growth."""
    for op, cid, ref, pending in list(entries(store)):
        with store._lock(f"web-{ref.asset_id}").commit():
            target = store._safe(f"shared/assets/objects/{ref.asset_id}")
            if pending.exists():
                if target.exists() and pending.samefile(target):
                    if pending.lstat().st_nlink != 2:
                        raise AssetError("asset_unsafe_file")
                else:
                    _regular(pending)
                pending.unlink()
            if target.exists():
                path = target.relative_to(store.home).as_posix()
                row = AssetRegistration(
                    cid, ref.asset_id, ref.size, ref.media_type, ref.origin, path, web="exclusive"
                )
                store.verify_resolved(
                    store.resolve(AssetSnapshot("0", (row,), 2), cid, ref.asset_id)
                )
                target.chmod(0o444)
                _register(store, cid, ref, None)
            with store._lock("registry").commit():
                op.unlink()
