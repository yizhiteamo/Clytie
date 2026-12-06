"""总览投影。守护进程只读配置和文件状态，账本查询交给运行中的伴侣。"""

from collections.abc import Mapping
from datetime import datetime, time, timedelta, timezone

from clytie.appearance import AppearanceFiles
from clytie.backup.coordination import run_sync
from clytie.backup.repository import INDEX
from clytie.plugin_host.snapshots import contained
from clytie.supervisor.common import read


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def companion_name(report, cid):
    config = report.plugin_configs.get(cid, {}).get("config", {})
    name = _mapping(config.get("names")).get("internal")
    return name if isinstance(name, str) and name else cid


def last_backup(home):
    # Reading the existing index must not initialize or migrate a backup repository.
    try:
        path = contained(home, home / "backups/regular" / INDEX)
        records = read(path, {}).get("records", {})
        dates = (datetime.fromisoformat(row["completed_at"]) for row in records.values())
        latest = max((date for date in dates if date.tzinfo), default=None)
        return latest.isoformat() if latest else None
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return None


def file_overview(home, cid, clock, report):
    row = next((row for row in report.companions if row["id"] == cid), {})
    layers = row.get("persona", ())
    settings = report.plugin_configs.get(cid, {})
    model = _mapping(settings.get("config", {}).get("model"))
    plugin = model.get("plugin")
    name = _mapping(settings.get("model")).get("model")
    try:
        files = AppearanceFiles(home, cid, clock)
        ready = files.path("appearance.md").is_file() or bool(files.manifest()["references"])
    except (ValueError, OSError):
        ready = False
    return {
        "persona": bool(layers) and all(layer["status"] == "found" for layer in layers),
        "appearance": ready,
        "model": {
            "plugin": plugin if isinstance(plugin, str) else None,
            "name": name if isinstance(name, str) else None,
        },
    }


async def live_overview(agent):
    tools = {
        name: (decl.get("ability", {}).get("name", name), bool(decl.get("heavy")))
        for name, (_, decl) in agent.declarations().items()
    }
    limits = {k: v["daily"] for k, v in agent.config.get("proactive", {}).get("tools", {}).items()}
    groups = {
        key
        for key, value in agent.instance.get("conversations", {}).items()
        if _mapping(value).get("kind") == "group"
    }
    ledger = agent.ledger
    return await run_sync(ledger, lambda: _activity(ledger, tools, limits, groups))


def _last_reply_at(ledger):
    # attempt 的主键是意图编号和重试次数。按写入顺序倒查，每条只按主键查对应意图。
    row = ledger.db.execute(
        """SELECT replace(json_extract(a.data,'$.receipt.at'), 'Z', '+00:00')
           FROM attempt a NOT INDEXED CROSS JOIN intent i
             ON i.id=json_extract(a.data,'$.receipt.intent_id')
           WHERE json_extract(a.data,'$.receipt.status')='sent'
             AND json_extract(i.data,'$.kind')='reply' AND json_extract(i.data,'$.status')='sent'
           ORDER BY a.rowid DESC LIMIT 1"""
    ).fetchone()
    return row[0] if row else None


def _activity(ledger, tools, limits, groups):
    now, zone = ledger.clock.now(), ledger.clock.local_tz
    day = now.astimezone(zone).date()
    yesterday, today, tomorrow = (
        datetime.combine(day + timedelta(days=offset), time(), zone)
        .astimezone(timezone.utc)
        .isoformat()
        for offset in (-1, 0, 1)
    )
    counts = ledger.proactive_counts()
    usage = [
        dict(
            tool=name,
            label=tools.get(name, (name, False))[0],
            used=counts.get(name, 0),
            limit=limit,
        )
        for name, limit in limits.items()
    ]
    events = [
        dict(at=at, kind="feed", label="发出动态")
        for (at,) in ledger.db.execute(
            """SELECT json_extract(data,'$.feed_at') AS at FROM intent
               WHERE json_extract(data,'$.kind')='feed' AND json_extract(data,'$.status')='sent'
               AND json_extract(data,'$.delete_target') IS NULL AND at >= ? AND at < ?""",
            (today, tomorrow),
        )
    ]
    # A task can have started before yesterday and still have completed today.
    rows = ledger.db.execute(
        """SELECT json_extract(data,'$.task_id'), json_extract(data,'$.tool'),
                  json_extract(data,'$.feed'), json_extract(data,'$.proactive'),
                  json_extract(data,'$.conversation_id'), json_extract(data,'$.requester.role'),
                  (SELECT json_extract(i.data,'$.conversation.kind') FROM inbound i
                   WHERE i.id=json_extract(record.data,'$.source_event_id')),
                  json_extract(data,'$.exec_status'),
                  coalesce(json_extract(data,'$.claimed_at'), json_extract(data,'$.started_at'),
                           json_extract(data,'$.created_at')) AS started,
                  json_extract(data,'$.finished_at') AS finished
           FROM record WHERE json_extract(data,'$.kind')='task'
             AND ((started >= ? AND started < ?) OR (finished >= ? AND finished < ?))
           ORDER BY started DESC, rowid DESC""",
        (yesterday, tomorrow, today, tomorrow),
    )
    tasks = []
    for task_id, tool, feed, proactive, conversation, role, source_kind, status, start, end in rows:
        label, heavy = tools.get(tool, (tool, False))
        if heavy and status == "ok" and end and today <= end < tomorrow:
            events.append(dict(at=end, kind="task", label=label))
        if len(tasks) == 8 or start < yesterday:
            continue
        # An admitted group need not be registered, and the registry may since have changed.
        scene = (
            source_kind
            if source_kind in {"group", "private"}
            else ("group" if conversation in groups else "private")
        )
        if feed or proactive:
            scene = "feed" if feed else "proactive"
        requester = "self" if feed or proactive else "owner" if role == "owner" else "member"
        duration = (datetime.fromisoformat(end) if end else now) - datetime.fromisoformat(start)
        tasks.append(
            dict(
                id=task_id,
                tool=tool,
                label=label,
                scene=scene,
                requester=requester,
                status=status,
                started_at=start,
                duration_seconds=max(0, int(duration.total_seconds())),
            )
        )
    return dict(
        last_reply_at=_last_reply_at(ledger),
        usage=usage,
        recent_tasks=tasks,
        today_events=sorted(events, key=lambda event: event["at"]),
    )
