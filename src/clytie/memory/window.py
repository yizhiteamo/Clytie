"""仅从持久化基线之后的账本构造回想窗口。"""

import json
from datetime import datetime

from clytie.kernel.ledger import encode
from clytie.kernel.transcripts import media_row, transcript
from clytie.sdk.types import RecollectMessage, RecollectRemembered, RecollectWindow


def highwater(ledger):
    return {
        name: ledger.db.execute(f'SELECT coalesce(max(rowid),0) FROM "{name}"').fetchone()[0]
        for name in ("inbound", "intent")
    }


def fresh_rows(ledger, progress, cid, *, skipping=False):
    rows = []
    end = dict(progress)
    for table in ("inbound", "intent"):
        for number, payload in ledger.db.execute(
            f"""SELECT rowid,data FROM "{table}" WHERE rowid>?
                AND json_extract(data,'$.conversation_id')=? ORDER BY rowid""",
            (progress.get(table, 0), cid),
        ):
            row = json.loads(payload)
            if (
                not skipping
                and table == "intent"
                and row.get("status") not in {"sent", "failed", "unknown"}
            ):
                break
            end[table] = number
            if table == "inbound":
                msg = row.get("message")
                if (
                    not msg
                    or row.get("reason") == "boundary_paused"
                    or row.get("state") == "dropped_on_restart"
                ):
                    continue
                # Project into the in-memory window only, before sizing it or citing a speaker.
                for index, part in enumerate(msg.get("parts") or []):
                    if part["type"] == "audio":
                        media = media_row(ledger, row["event_id"], index)
                        if not skipping and media and media["status"] == "pending":
                            return [], dict(progress)
                        words = transcript(media)
                        if words:
                            msg["parts"][index] = {"type": "text", "text": words}
                at = row.get("content_written_at") or msg["sent_at"]
            else:
                if (
                    row.get("status_reaction")
                    or row.get("kind") == "react"
                    or row.get("status") == "failed"
                ):
                    continue
                at = row["created_at"]
            rows.append((datetime.fromisoformat(at), table, number, row))
    inbound = [r for r in rows if r[1] == "inbound"]
    intents = [r for r in rows if r[1] == "intent"]
    merged, left, right = [], 0, 0
    while left < len(inbound) or right < len(intents):
        if right == len(intents) or (left < len(inbound) and inbound[left][0] <= intents[right][0]):
            merged.append(inbound[left])
            left += 1
        else:
            merged.append(intents[right])
            right += 1
    return merged, end


class WindowActors(dict):
    """本体持有的身份依据，不属于交给扩展的 RecollectWindow。"""

    def __init__(self):
        super().__init__()
        self.reply_roles = {}


def reply_role(ledger, ref, conversation, store):
    if not ref or ref.get("conversation_id") != conversation.conversation_id:
        return None
    from clytie.kernel.projection import visible

    def readable(row):
        return row is not None and visible(
            row,
            scene=conversation.scene,
            conversation_id=conversation.conversation_id,
            private_scenes=store.config.get("memory", {}).get("private_scenes", ["owner_private"]),
        )

    row = ledger.get("inbound", f"{ref['channel_id']}:{ref['platform_message_id']}")
    msg = row and row.get("message")
    if msg and msg["ref"] == ref:
        if row.get("reason") != "boundary_paused" and readable(row):
            return msg["sender"]["role"]
        return None
    for (intent_id,) in ledger.db.execute(
        """SELECT json_extract(data,'$.intent_id') FROM attempt
           WHERE json_extract(data,'$.receipt.status')='sent'
             AND json_extract(data,'$.receipt.platform_message_id')=?""",
        (ref["platform_message_id"],),
    ):
        intent = ledger.get("intent", intent_id)
        if (
            intent is not None
            and intent["channel_id"] == ref["channel_id"]
            and intent["conversation_id"] == ref["conversation_id"]
            and readable(ledger.get("record", intent["trace_id"]))
        ):
            return "self"
    return None


def _missing_traces(ledger, rows):
    events = [
        row["event_id"]
        for _, table, _, row in rows
        if table == "inbound" and not row.get("trace_id")
    ]
    if not events:
        return {}
    return dict(
        ledger.db.execute(
            """SELECT json_extract(data,'$.source_event_id'), id FROM record
               WHERE json_extract(data,'$.source_event_id') IN (SELECT value FROM json_each(?))""",
            (encode(events),),
        )
    )


def build_window(rows, conversation, reader, store, *, ledger=None):
    labels, actors, messages, refs, traces = {}, WindowActors(), [], {}, []
    missing = _missing_traces(ledger, rows) if ledger is not None else {}

    def label(actor):
        if actor not in labels:
            name = f"speaker_{len(labels) + 1}"
            labels[actor] = name
            actors[name] = actor
        return labels[actor]

    for _, table, _, row in rows:
        if table == "inbound":
            msg = row["message"]
            actor = msg["sender"]
            speaker = label(actor["actor_id"])
            role = actor["role"]
            role = role if role in {"owner", "peer", "member"} else "member"
            parts = msg.get("parts") or []
            reply_to = refs.get(json.dumps(msg.get("reply_to"), sort_keys=True))
            if reply_to is None and ledger is not None:
                actors.reply_roles[len(messages) + 1] = reply_role(
                    ledger, msg.get("reply_to"), conversation, store
                )
            refs[json.dumps(msg["ref"], sort_keys=True)] = len(messages) + 1
            trace = row.get("trace_id") or missing.get(row.get("event_id"))
        else:
            speaker, role, reply_to = label("self"), "self", None
            parts = row.get("parts") or []
            trace = row.get("trace_id")
        if trace:
            traces.append(trace)
        text = "".join(part.get("text", "") for part in parts if part.get("type") == "text")
        if table == "intent" and row["status"] == "unknown":
            text = "（是否发出不确定）" + text
        mentions = [
            label("self" if part.get("is_self") else part["actor_id"])
            for part in parts
            if part.get("type") == "mention" and not part.get("everyone")
        ]
        messages.append(
            RecollectMessage(
                number=len(messages) + 1,
                speaker=speaker,
                role=role,
                text=text,
                reply_to=reply_to,
                mentions=mentions,
            )
        )
    changed = set()
    for trace in traces:
        changed.update(
            row[0]
            for row in store.db.execute(
                "SELECT record_id FROM revisions WHERE trace=? AND operator='owner'", (trace,)
            )
        )
    retracted = [
        r for rid in sorted(changed) if (r := store.get_raw(rid)) is not None and r.retracted
    ]
    remembered = [
        RecollectRemembered(label=key, kind=r.kind, content=r.content, visibility=r.visibility)
        for key, r in reader.labels.items()
        if r.record_id in changed
    ]
    return (
        RecollectWindow(
            scene=conversation.scene,
            conversation_kind=conversation.kind,
            messages=messages,
            remembered=remembered,
            retracted_count=len(retracted),
        ),
        actors,
        retracted,
        "..".join([traces[0], traces[-1]]) if traces else None,
    )


def involved(window, actors, instance):
    labels = {m.speaker for m in window.messages if m.role in {"owner", "self"}}
    labels.update(
        label
        for label, actor in actors.items()
        if actor == "self" or instance.get("people", {}).get(actor, {}).get("role") == "owner"
    )
    return any(
        m.role in {"owner", "self"}
        or bool(labels.intersection(m.mentions))
        or any(n.number == m.reply_to and n.role in {"owner", "self"} for n in window.messages)
        or getattr(actors, "reply_roles", {}).get(m.number) in {"owner", "self"}
        for m in window.messages
    )


def latest_activity(ledger, progress, cid):
    times = [
        at
        for (at,) in ledger.db.execute(
            """SELECT json_extract(data,'$.content_written_at') FROM inbound
               WHERE rowid>? AND json_extract(data,'$.conversation_id')=?""",
            (progress.get("inbound", 0), cid),
        )
    ]
    # 安静判断覆盖未终结发送及后续行。begin_attempt 在同一事务递增次数并写入对应主键。
    keys = []
    for key, created, count in ledger.db.execute(
        """SELECT id,json_extract(data,'$.created_at'),json_extract(data,'$.attempts')
           FROM intent WHERE rowid>? AND json_extract(data,'$.conversation_id')=?""",
        (progress.get("intent", 0), cid),
    ):
        times.append(created)
        keys.extend(encode([key, n]) for n in range(1, count + 1))
    if keys:
        for started, received in ledger.db.execute(
            """SELECT json_extract(data,'$.started_at'),json_extract(data,'$.receipt_written_at')
               FROM attempt WHERE id IN (SELECT value FROM json_each(?))""",
            (encode(keys),),
        ):
            times.append(started)
            if received:
                times.append(received)
    return max(datetime.fromisoformat(at) for at in times)
