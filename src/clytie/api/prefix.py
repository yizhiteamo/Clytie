"""Read local prefix traces without needing a live companion."""

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import mean

from clytie.plugin_host.snapshots import contained

ROUTE = "/companions/<cid>/diagnostics/prefix"
CHAT = {"batch", "self", "in"}
HEAD = re.compile(
    r"head:(behavior|speech|relationship|abilities|persona_[1-9][0-9]*|floor|appearance|appearance_rules|self_config)"
)


def compare(previous, current):
    """Compare the previous dialogue only. Batch labels can become history labels."""
    old = [s for s in previous if s.get("prefix", True)]
    new = [s for s in current if s.get("prefix", True)]

    def difference(category, index):
        return category, sum(s["tokens"] for s in new[index:])

    for index, left in enumerate(old):
        kind = left["name"]
        if kind not in CHAT and not (kind in ("config", "tools") or HEAD.fullmatch(kind)):
            break
        right = new[index] if index < len(new) else None
        if (
            right
            and left["hash"] == right["hash"]
            and (kind == right["name"] or kind in CHAT and right["name"] in CHAT)
        ):
            continue
        if kind in ("config", "tools"):
            return difference(kind, index)
        if right and HEAD.fullmatch(right["name"]):
            if not HEAD.fullmatch(kind) or any(s["name"] == kind for s in new[index + 1 :]):
                return difference(right["name"], index)
        if HEAD.fullmatch(kind):
            return difference(kind, index)
        if not right or right["name"] not in CHAT:
            return difference("removed", index)
        if left["id"] != right["id"]:
            if any(s.get("id") == right["id"] for s in old[index + 1 :]):
                window = not any(s["name"] in CHAT for s in old[:index])
                return difference("window" if window else "removed", index)
            if any(s.get("id") == left["id"] for s in new[index + 1 :]):
                return difference("inserted", index)
        if left["attached"] != right["attached"]:
            step = (
                left["attached"] > right["attached"]
                and left["placeholders"] < right["placeholders"]
            )
            return difference("image_step" if step else "image_other", index)
        return difference("changed:self" if kind == "self" else "changed:in", index)
    return "none", 0


def average(values):
    numbers = [v for v in values if type(v) in (int, float)]
    return round(mean(numbers), 1) if numbers else None


def summarize(rows, names, since):
    last = {}
    buckets = defaultdict(list)
    counts = Counter()
    kinds = {}
    for at, row in sorted(rows, key=lambda pair: pair[0]):
        if row["round"] != 1 or row.get("attempt", 0):
            continue
        cid = row["conversation"]
        previous = last.get(cid)
        last[cid] = at, row
        if at < since:
            continue
        counts[cid] += 1
        kinds[cid] = row["kind"]
        category, rewrite, interval = "unpaired", None, "unpaired"
        if previous and previous[1]["run"] == row["run"]:
            gap = (at - previous[0]).total_seconds()
            if gap <= 1800:
                interval = "0-5" if gap <= 300 else "5-30"
                category, rewrite = compare(previous[1]["segments"], row["segments"])
        for group in ("all",) if interval == "unpaired" else ("all", interval):
            buckets[cid, group, category].append(
                (rewrite, row.get("cached_input_tokens"), row.get("cache_write_input_tokens"))
            )

    aliases = {}
    sequence = Counter()
    for cid, _ in counts.most_common():
        if cid in names:
            aliases[cid] = names[cid]
        else:
            kind = "group" if kinds[cid] == "group" else "private"
            sequence[kind] += 1
            while f"{kind}-{sequence[kind]}" in names.values():
                sequence[kind] += 1
            aliases[cid] = f"{kind}-{sequence[kind]}"
    totals = Counter()
    for (cid, group, _), values in buckets.items():
        totals[cid, group] += len(values)
    result = []
    for (cid, group, category), values in buckets.items():
        rewrite, hits, writes = zip(*values)
        result.append(
            dict(
                conversation=aliases[cid],
                interval=group,
                category=category,
                count=len(values),
                percent=round(100 * len(values) / totals[cid, group], 2),
                rewrite=average(rewrite),
                cached=average(hits),
                written=average(writes),
            )
        )
    return result


def valid_segments(segments):
    if not isinstance(segments, list) or not segments:
        return False
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("name"), str):
            return False
        if not isinstance(segment.get("hash"), str) or type(segment.get("tokens")) is not int:
            return False
        if segment["name"] in CHAT and (
            not isinstance(segment.get("id"), str)
            or any(type(segment.get(key)) is not int for key in ("attached", "placeholders"))
        ):
            return False
    return True


def report(home, cid, now, hours, instance):
    from clytie.admission import Admission
    from clytie.config import thaw

    directory = contained(home, home / "companions" / cid / "logs" / "prefix")
    now = now.astimezone(timezone.utc)
    since = now - timedelta(hours=hours)
    start = since - timedelta(minutes=30)
    names = {}

    admission = Admission({}, thaw(instance or {}))
    for key in admission.conversations:
        actor = admission.private_actors.get(key)
        names[key] = "owner" if actor and actor.role == "owner" else key
    rows = []
    day = start.date()
    while day <= now.date():
        path = contained(directory, directory / f"{day}.jsonl")
        day += timedelta(days=1)
        if not path.is_file():
            continue
        with path.open("rb") as file:
            for line in file:
                try:
                    row = json.loads(line)
                    at = datetime.fromisoformat(row["at"])
                    if (
                        row["version"] == 1
                        and start <= at <= now
                        and row["round"] == 1
                        and isinstance(row.get("conversation"), str)
                        and row.get("kind") in ("private", "group")
                        and isinstance(row.get("run"), str)
                        and valid_segments(row.get("segments"))
                    ):
                        rows.append((at, row))
                except (KeyError, ValueError, TypeError):
                    continue
    return {"hours": hours, "rows": summarize(rows, names, since)}
