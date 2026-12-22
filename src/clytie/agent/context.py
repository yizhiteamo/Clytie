"""从同一本账本装配上下文；不向插件开放账本。"""

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import cached_property, partial
from itertools import chain, count
from typing import NamedTuple

from pydantic import TypeAdapter

from clytie.backup.coordination import run_sync
from clytie.kernel.feed import feed_conversation, recent_feed
from clytie.kernel.projection import visible
from clytie.sdk.types import (
    Actor,
    AssetRef,
    ChatMessage,
    ContextRequest,
    MessagePart,
    MessageRef,
    TextPart,
)

from .appearance import RULES as APPEARANCE_RULES
from .chat_time import current_time_line
from .forward import MediaLayout, render_forward
from .image_context import MEDIA_REMINDER, Slot
from .materials import Materials
from .policy import actor_label, text_parts
from .private_order import PrivateOrder
from .reply_references import RULE as REPLY_RULE
from .reply_references import ReplyReferences
from .reply_window import Line, render_window
from .task_context import current_tasks
from .video import source as video_source
from .voice_context import VOICE_REMINDER, VoiceProjection
from .web_sharing import Sharing, previous_shares

PART = TypeAdapter(MessagePart)
PART_LABELS = {
    "image": "[图片]",
    "audio": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "quote": "[引用]",
    "unknown": "[不支持的消息]",
}


def message(role, text):
    return ChatMessage(role=role, parts=[TextPart(text=text)])


def share_marker(record, intent):
    if record.get("feed_share_of") and not (intent.get("split") or {}).get("index"):
        return "（你把刚发的动态分享到了群里）"
    return ""


def share_explanation(config, conversation, owner_private):
    targets = config.get("share_to")
    if not targets:
        return ""
    if owner_private:
        destination = "主人指定的群"
    elif conversation.kind == "group" and conversation.conversation_id in targets:
        destination = "这个群"
    else:
        return ""
    qualifier = "" if config.get("share") == "all" else "带漫画的"
    return f"你发的{qualifier}动态会同时分享到{destination}"


def history_time(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")


class HistoryMessage(NamedTuple):
    at: str
    role: str
    sender: Actor | None
    key: str
    prefix: str
    parts: list
    ref: dict | None
    display_time: datetime
    historical: bool
    marker: str = ""

    @property
    def display_prefix(self):
        return self.prefix + self.marker


def reply_history(history, events, catch_up, visible_sources, limits, labels):
    window = history[-limits.get("max_messages", 100) :]
    single_limit = limits.get("max_single_message_chars", 2000)
    batch = []
    for event in events:
        historical = catch_up and event.event_id in catch_up.historical
        at = event.message.sent_at if historical else event.received_at
        batch.append((event.event_id, history_time(at.isoformat())))
    while True:
        cutoff = window[0][0].at if window else None
        preceding = (
            list(catch_up.prior_context(events, cutoff, visible_sources)) if catch_up else []
        )
        labels.select(
            [
                *((item.key, item.at) for item, *_ in window if item.ref),
                *((item.key, item.at) for item, _ in preceding if item.ref),
                *batch,
            ]
        )
        remaining, kept = limits.get("max_chars", 20_000), []
        for item, content, _, offsets in reversed(window):
            line = labels.line(item.key, item.ref, content, limit=single_limit, remaining=remaining)
            if line is None:
                break
            body, shift = line
            kept.append((item, body, shift, offsets))
            remaining -= len(body)
        if len(kept) == len(window):
            return list(reversed(kept)), preceding
        # Reconsider the catch-up cutoff and label eligibility after dropping older history.
        window = window[-len(kept) :] if kept else []


class LedgerSnapshot:
    def __init__(self, tables):
        self.tables = tables

    @cached_property
    def media(self):
        return {
            (row["record_id"], row["part_index"], row["sub_index"]): row
            for row in self.tables.get("inbound_media", [])
        }

    @cached_property
    def inbound_by_id(self):
        return {row["event_id"]: row for row in self.rows("inbound")}

    @cached_property
    def inbound_order(self):
        return {key: index * 2 for index, key in enumerate(self.inbound_by_id)}

    def history_order(self, key):
        if key in self.inbound_order:
            return self.inbound_order[key]
        intent = self.get("intent", key)
        if intent is None:
            return len(self.inbound_order) * 2 + 1
        record = self.get("record", intent["trace_id"])
        return (
            self.inbound_order.get(record.get("source_event_id"), len(self.inbound_order) * 2) + 1
        )

    @cached_property
    def inbound_by_ref(self):
        rows = {}
        for row in self.rows("inbound"):
            if message := row.get("message"):
                ref = message["ref"]
                key = (ref["channel_id"], ref["conversation_id"], ref["platform_message_id"])
                rows.setdefault(key, row)
        return rows

    @cached_property
    def attempts_by_platform_message(self):
        rows = defaultdict(list)
        for attempt in self.rows("attempt"):
            if platform_id := (attempt.get("receipt") or {}).get("platform_message_id"):
                rows[platform_id].append(attempt)
        return rows

    @cached_property
    def by_id(self):
        return {
            table: {row[field]: row for row in self.rows(table)}
            for table, field in (("record", "trace_id"), ("intent", "intent_id"))
        }

    def rows(self, table):
        return self.tables[table]

    @cached_property
    def latest_attempts(self):
        latest = {}
        for attempt in self.rows("attempt"):
            key = attempt["intent_id"]
            if key not in latest or attempt["n"] > latest[key]["n"]:
                latest[key] = attempt
        return latest

    def get(self, table, key):
        return self.by_id[table].get(key)


class Context:
    def __init__(self, agent):
        self.agent = agent
        self.private_windows = {}
        self._snapshot_revisions = count(1)

    def remember_private(self, conversation_id, window):
        previous = self.private_windows.get(conversation_id)
        if previous is None or window.revision > previous.revision:
            self.private_windows[conversation_id] = window

    def read_mention_names(self, conversation, tables, messages, quotes=()):
        """Read only sender metadata, including when a judgment omits older chat bodies."""
        sources = {conversation.conversation_id}
        sources.update(ref.conversation_id for ref in quotes)
        sources.update(msg.reply_to.conversation_id for msg in messages if msg.reply_to)
        targets = {
            part.actor_id
            for msg in messages
            for part in msg.parts
            if part.type == "mention"
            and not part.everyone
            and not part.is_self
            and not part.display_name
        }
        stored_parts = chain(
            (
                (row.get("message") or {}).get("parts")
                for row in tables["inbound"]
                if row["conversation_id"] in sources
            ),
            (row.get("parts") for row in tables["intent"] if row["conversation_id"] in sources),
        )
        targets.update(
            part["actor_id"]
            for parts in stored_parts
            for part in parts or []
            if part["type"] == "mention"
            and not part.get("everyone")
            and not part["is_self"]
            and not part.get("display_name")
        )
        if not targets:
            return {}
        sql = """SELECT json_extract(data,'$.message.sender.actor_id'),
                        json_extract(data,'$.message.sender.display_name'),
                        CASE WHEN json_extract(data,'$.historical')
                             THEN json_extract(data,'$.message.sent_at')
                             ELSE json_extract(data,'$.received_at') END
                 FROM inbound WHERE json_extract(data,'$.conversation_id')=?
                   AND json_extract(data,'$.channel_id')=?
                   AND json_extract(data,'$.message.sender.actor_id') IN (SELECT value FROM json_each(?))
                   AND json_extract(data,'$.reason') IS NOT 'boundary_paused'
                   AND json_extract(data,'$.message.sender') IS NOT NULL
                   AND (json_extract(data,'$.state') IN ('processing','ignored','merged')
                        OR (json_extract(data,'$.state')='received'
                            AND id IN (SELECT value FROM json_each(?))))"""
        current_ids = [f"{m.ref.channel_id}:{m.ref.platform_message_id}" for m in messages]
        params = (
            conversation.conversation_id,
            conversation.channel_id,
            json.dumps(sorted(targets)),
            json.dumps(current_ids),
        )
        latest = {}
        for actor_id, name, at in self.agent.ledger.db.execute(sql + " ORDER BY rowid", params):
            instant = history_time(at)
            if actor_id not in latest or instant >= latest[actor_id][0]:
                latest[actor_id] = (instant, name)
        return {actor_id: name for actor_id, (_, name) in latest.items()}

    def render_parts(
        self, parts, names, *, positions=None, judgment=False, forwarded=None, videos=None
    ):
        """Keep numbered image positions separate from literal text in the message."""

        def plain(items, index):
            part = items[index]
            if part.type == "mention":
                people = self.agent.instance.get("people", {})
                if part.everyone:
                    label = "全体成员"
                elif items is not parts:
                    return "@" + (part.display_name or "某人")
                elif part.is_self:
                    label = "你"
                elif people.get(part.actor_id, {}).get("role") == "owner":
                    label = "主人"
                else:
                    name = part.display_name or names.get(part.actor_id) or ""
                    label = f"{part.actor_id}（昵称：{name}）"
                return f"[@{label}]"
            if part.type == "link":
                previous = items[index - 1] if index else None
                duplicate = previous and previous.type == "card" and previous.title == part.title
                title = f"{part.title} " if part.title and not duplicate else ""
                return f"[链接：{title}{part.url}]"
            if part.type == "sticker":
                return f"[表情：{part.summary}]" if part.summary else "[表情]"
            if part.type in PART_LABELS:
                return PART_LABELS[part.type]
            return text_parts([part])

        rendered = []
        pos = 0
        for index, part in enumerate(parts):
            if part.type == "forward":
                text, offsets = render_forward(part, self.agent.clock.local_tz, plain)
                if forwarded is not None:
                    forwarded.append(pos)
                if positions is not None:
                    positions.extend((pos + off, index, sub) for sub, off in enumerate(offsets))
            elif judgment and part.type in {"image", "sticker"}:
                label = "图片" if part.type == "image" else "表情"
                text = f"[{label}{index + 1}]"
            else:
                text = plain(parts, index)
                if part.type == "video" and videos is not None:
                    videos.append((pos, index, part))
                if part.type == "image" and positions is not None:
                    positions.append((pos, index, -1))
            rendered.append(text)
            pos += len(text) + 1
        return "\n".join(rendered)

    def visible(self, row, conversation):
        return visible(
            row,
            scene=conversation.scene,
            conversation_id=conversation.conversation_id,
            private_scenes=self.agent.config.get("memory", {}).get(
                "private_scenes", ["owner_private"]
            ),
        )

    def render_with_images(
        self,
        parts,
        media,
        key,
        at,
        rank,
        prefix,
        outgoing=False,
        *,
        render,
        sender=None,
        deliveries=None,
    ):
        positions = []
        forwarded = []
        videos = []
        text = render(parts, positions=positions, forwarded=forwarded, videos=videos)
        offsets = MediaLayout()
        if not outgoing and sender and videos:
            offsets.videos = [
                (len(prefix) + pos, video_source(key, index), (part, actor_label(sender)))
                for pos, index, part in videos
            ]
        if forwarded or positions:
            offsets.media_at = len(prefix) + min(
                forwarded[:1] + [pos for pos, _, _ in positions[:1]]
            )
        if not self.agent.features.supports_images:
            return text, offsets
        for pos, index, sub in positions:
            row = media.get((key, index, sub))
            delivery = deliveries.get((key, index)) if outgoing and deliveries else None
            if outgoing:
                asset = parts[index].asset if sub == -1 else None
                if not asset and delivery != ():
                    continue
            elif row:
                asset = AssetRef.model_validate(row["asset"]) if row.get("asset") else None
            else:
                continue
            slot = Slot(
                (key, index) if outgoing else (key, index, sub),
                at,
                rank,
                ("expired" if delivery == () else "ok") if outgoing else row["status"],
                None if delivery == () else asset,
                bool(row and row.get("first_frame")),
                outgoing,
                delivery_source=delivery,
            )
            offsets.images.append((len(prefix) + pos, slot))
        return text, offsets

    async def quote(
        self,
        ref,
        conversation,
        authors=None,
        *,
        ledger=None,
        image_info=None,
        image_rank=1,
        render_parts=None,
        voice=None,
    ):
        if ledger is None:
            tables = await run_sync(self.agent.ledger, self._read_tables, conversation, [], [ref])
            ledger = LedgerSnapshot(tables)
        render_parts = render_parts or partial(
            self.render_parts, names=ledger.tables["mention_names"]
        )
        key = (ref.channel_id, ref.conversation_id, ref.platform_message_id)
        if row := ledger.inbound_by_ref.get(key):
            if row.get("reason") != "boundary_paused" and self.visible(row, conversation):
                if authors is not None:
                    authors.append(Actor.model_validate(row["message"]["sender"]))
                parts = [PART.validate_python(p) for p in row["message"]["parts"] or []]
                if voice is None:
                    voice = VoiceProjection(ledger.media)
                parts = voice.parts(row["event_id"], parts)
                if image_info:
                    offsets, media, prefix = image_info
                    body, extra = self.render_with_images(
                        parts,
                        media,
                        row["event_id"],
                        row["received_at"],
                        image_rank,
                        prefix,
                        sender=Actor.model_validate(row["message"]["sender"]),
                        render=render_parts,
                    )
                    offsets.add_quote(extra)
                    return body
                return render_parts(parts)
            return "引用了一条看不到的消息"
        for attempt in ledger.attempts_by_platform_message.get(ref.platform_message_id, ()):
            row = ledger.get("intent", attempt["intent_id"])
            record = ledger.get("record", row["trace_id"])
            if (
                row["channel_id"] == ref.channel_id
                and row["conversation_id"] == ref.conversation_id
                and self.visible(record, conversation)
            ):
                parts = [PART.validate_python(p) for p in row.get("parts") or []]
                marker = share_marker(record, row)
                if image_info:
                    offsets, media, prefix = image_info
                    body, extra = self.render_with_images(
                        parts,
                        media,
                        row["intent_id"],
                        row.get("created_at", record["created_at"]),
                        image_rank,
                        prefix + marker,
                        outgoing=True,
                        deliveries=ledger.tables.get("deliveries"),
                        render=render_parts,
                    )
                    offsets.add_quote(extra)
                    return marker + body
                return marker + render_parts(parts)
        return "引用了一条看不到的消息"

    def history_rows(self, ledger, conversation, current_ids, *, keys=None):
        """Shared projection for the reply and attention models, before either applies its budget."""
        for row in ledger.rows("inbound"):
            if (
                (keys is not None and row["event_id"] not in keys)
                or row["event_id"] in current_ids
                or row["conversation_id"] != conversation.conversation_id
                or row["state"] not in {"processing", "ignored", "merged"}
                or row.get("reason") == "boundary_paused"
                or not row.get("message")
                or not self.visible(row, conversation)
            ):
                continue
            msg = row["message"]
            sender = Actor.model_validate(msg["sender"])
            at = history_time(msg["sent_at"] if row.get("historical") else row["received_at"])
            yield HistoryMessage(
                at,
                "user",
                sender,
                row["event_id"],
                f"{sender.role} {actor_label(sender)}：",
                msg["parts"] or [],
                msg.get("ref"),
                datetime.fromisoformat(at),
                bool(row.get("historical")),
            )
        for row in ledger.rows("intent"):
            if (
                (keys is not None and row["intent_id"] not in keys)
                or row["conversation_id"] != conversation.conversation_id
                or row["status"] not in {"sent", "unknown"}
                or row["status_reaction"]
            ):
                continue
            record = ledger.get("record", row["trace_id"])
            if not self.visible(record, conversation):
                continue
            created = history_time(row.get("created_at", record["created_at"]))
            attempt = ledger.latest_attempts.get(row["intent_id"], {})
            delivered = (
                (attempt.get("receipt") or {}).get("at")
                if row["status"] == "sent"
                else attempt.get("started_at")
            )
            yield HistoryMessage(
                created,
                "assistant",
                None,
                row["intent_id"],
                "[不确定是否发出]" if row["status"] == "unknown" else "",
                row.get("parts") or [],
                None,
                datetime.fromisoformat(history_time(delivered) if delivered else created),
                False,
                share_marker(record, row),
            )

    def _read_history_tables(self, conversation, messages, quotes=()):
        tables = {
            table: self.agent.ledger.rows(table)
            for table in (
                "record",
                "intent",
                "inbound",
                "inbound_media",
                "attempt",
            )
        }
        # Snapshot the exact source of each linked position. An empty tuple
        # keeps its number reserved after cleanup. Legacy intents have no entry.
        scope = Sharing(self.agent, conversation, None)
        deliveries = {}
        for row in tables["intent"]:
            if (
                "web_image_sources" in row
                and row["conversation_id"] == conversation.conversation_id
            ):
                for i, part in enumerate(row.get("parts") or ()):
                    if part.get("asset"):
                        ref = AssetRef.model_validate(part["asset"])
                        deliveries[row["intent_id"], i] = scope.delivery_source(row, i, ref) or ()
                    elif (
                        part["type"] == "image"
                        and i < len(row["web_image_sources"])
                        and row["web_image_sources"][i] is None
                    ):
                        deliveries[row["intent_id"], i] = ()
        tables["deliveries"] = deliveries
        tables["mention_names"] = self.read_mention_names(conversation, tables, messages, quotes)
        return tables

    def _read_tables(self, conversation, messages, quotes=()):
        tables = self._read_history_tables(conversation, messages, quotes)
        tables.update(
            invocation=self.agent.ledger.rows("invocation"), audit=self.agent.ledger.rows("audit")
        )
        return tables

    def _snapshot(self, conversation, preparing, messages, main_reply=False):
        ledger = self.agent.ledger
        with ledger.transaction():
            tables = self._read_tables(conversation, messages)
            if main_reply and conversation.kind == "private":
                tables["snapshot_at"] = self.agent.clock.now().isoformat()
                tables["snapshot_revision"] = next(self._snapshot_revisions)
                cid = conversation.conversation_id
                previous = self.private_windows.get(cid)
                tables["receipt_revision"], tables["new_receipts"] = ledger.visible_receipts_since(
                    cid,
                    previous.receipt_revision if previous else 0,
                    self.agent.config.get("context", {}).get("max_messages", 100),
                )
            snapshot = LedgerSnapshot(tables)
            groups = {}
            for row in snapshot.rows("intent"):
                if row.get("split") and row["conversation_id"] == conversation.conversation_id:
                    record = snapshot.get("record", row["trace_id"])
                    if self.visible(record, conversation):
                        groups.setdefault(row["split"]["group_id"], []).append(row)
            announced = {
                a.get("group_id")
                for a in snapshot.rows("audit")
                if a["kind"] == "partial_group_context"
            }
            pending = set()
            for group, rows in groups.items():
                if (
                    group not in announced
                    and any(r["status"] in {"sent", "unknown"} for r in rows)
                    and not all(r["status"] == "sent" for r in rows)
                    and not any(r["status"] in {"pending", "sending", "retry_wait"} for r in rows)
                ):
                    if preparing:
                        pending.add(group)
                    else:
                        ledger.audit("partial_group_context", group_id=group)
            return tables, pending

    async def plugin_sections(self, conversation, actor, available_tools):
        agent = self.agent
        budget = agent.config.get("context", {}).get("material_budget_chars", 6000)
        sections = await agent.host.context_sections(
            agent.cid,
            ContextRequest(
                scene=conversation.scene,
                actor=actor,
                budget_chars=budget,
                conversation=conversation,
                has_appearance=bool(agent.appearance.description)
                or any(ref.state == "current" for ref in agent.appearance.references),
            ),
            conversation_id=conversation.conversation_id,
            available_tools=available_tools,
        )
        return [message("system", s.title + "\n" + s.text) for s in sections]

    async def build(
        self,
        conversation,
        actor,
        events,
        capabilities,
        *,
        mode=None,
        extra="",
        proactive=False,
        memory_trace=None,
        images=None,
        materials=None,
        use=None,
        available_tools=(),
        catch_up=None,
        reply_refs=None,
        main_reply=False,
        task_history=None,
    ):
        agent = self.agent
        writing_feed = conversation.conversation_id is None
        if writing_feed:

            def read_feed_tasks():
                records = [
                    r for r in agent.ledger.rows("record") if r.get("feed") and r["kind"] == "task"
                ]
                traces = {r["trace_id"] for r in records}
                return {
                    "record": records,
                    "invocation": [
                        i for i in agent.ledger.rows("invocation") if i["trace_id"] in traces
                    ],
                    "inbound_media": [],
                    "intent": [],
                    "mention_names": {},
                }

            tables, pending = await run_sync(agent.ledger, read_feed_tasks), set()
        else:
            tables, pending = await run_sync(
                agent.ledger,
                self._snapshot,
                conversation,
                use is not None,
                [e.message for e in events],
                main_reply,
            )
        if use is not None:
            use.partial_groups.update(pending)
        ledger = LedgerSnapshot(tables)
        render = partial(self.render_parts, names=tables["mention_names"])
        media = ledger.media
        voice = VoiceProjection(media)
        if not agent.features.supports_images:
            capabilities += "\n当前模型看不到图片"
        abilities = ""
        partner = (
            agent.admission.private_actors.get(conversation.conversation_id) if proactive else actor
        )
        owner = partner is not None and partner.role == "owner" and not writing_feed
        catalog = agent.ability_catalog() if main_reply else None
        if main_reply:
            owner_private = owner and conversation.kind == "private"
            abilities = catalog.render(
                "group" if writing_feed else conversation.kind,
                owner_private=owner_private,
                sharing_access=None
                if writing_feed
                else Sharing(agent, conversation, partner).overview(),
                supports_images=agent.features.supports_images,
                has_appearance=bool(agent.appearance.description or agent.appearance.references),
            )
        head = images.head if main_reply and images else []
        if main_reply and images:
            persona = agent.persona.render(conversation.scene, abilities=abilities, sections=head)
        else:
            persona = agent.persona.render(conversation.scene, abilities=abilities)
        if agent.appearance.description:
            head.append(("appearance", "当前形象描述：\n" + agent.appearance.description))
            persona += "\n" + head[-1][1]
        if agent.appearance.description or agent.appearance.references:
            head.append(
                (
                    "appearance_rules",
                    "无论人设或形象描述怎样写，认图都遵守以下规则。\n" + APPEARANCE_RULES,
                )
            )
            persona += "\n" + head[-1][1]
        capability_state = "能力状态：\n" + capabilities
        if main_reply:
            capability_state = current_time_line(agent.clock) + "\n" + capability_state
        result = [message("system", persona), message("system", capability_state)]
        labels = ReplyReferences(reply_refs if reply_refs is not None else {})
        if not main_reply and events and not proactive and conversation.kind == "group":
            record = ledger.get("record", memory_trace)
            if record is None or record["kind"] != "task":
                labels.start(ledger.rows("inbound"), conversation)
                result.append(message("system", REPLY_RULE))
        cutoff = agent.clock.now() - timedelta(hours=24)
        records = [
            r
            for r in ledger.rows("record")
            if r["kind"] == "task"
            and r["conversation_id"] == conversation.conversation_id
            and datetime.fromisoformat(r["created_at"]) >= cutoff
            and self.visible(r, conversation)
        ]
        hidden_tools = (
            (catalog or agent.ability_catalog()).hidden_private
            if not owner and (records or main_reply)
            else ()
        )
        summaries = []
        for row in records[-10:]:
            invocations = [i for i in ledger.rows("invocation") if i["trace_id"] == row["trace_id"]]
            summaries.append(
                {
                    k: row.get(k)
                    for k in (
                        "task_id",
                        "tool",
                        "requester",
                        "exec_status",
                        "delivery_status",
                        "finished_at",
                    )
                }
            )
            if row.get("proactive"):
                summaries[-1]["origin"] = "proactive"
            hidden = row["tool"] in hidden_tools
            if hidden:
                summaries[-1]["tool"] = "委托"
            summaries[-1]["summary"] = [
                {
                    "plan": (i.get("plan") or {}).get("summary", ""),
                    "result": (i.get("result") or {}).get("content", "")[:200],
                }
                for i in invocations
                if not hidden
                and i.get("tool") not in hidden_tools
                and not (i.get("result") or {}).get("material")
            ]
        result.append(message("system", "最近任务：" + json.dumps(summaries, ensure_ascii=False)))
        if main_reply:
            target = (
                feed_conversation(conversation.channel_id, conversation.scene)
                if writing_feed
                else conversation
            )
            active = current_tasks(self, ledger, target, catalog, hidden_tools)
            if active:
                result.append(message("system", active))
        if agent.config.get("feed") and (writing_feed or conversation.scene != "stranger_private"):
            owner_private = (
                owner
                and conversation.kind == "private"
                and partner.actor_id == agent.admission.owner
            )
            explanation = share_explanation(agent.config["feed"], conversation, owner_private)
            summary, numbers = await run_sync(
                agent.ledger,
                partial(
                    recent_feed,
                    agent.ledger,
                    owner_private=owner_private and not proactive,
                    explanation=explanation,
                ),
            )
            result.append(message("system", summary))
            if images is not None:
                images.feed_refs = numbers
        if writing_feed:
            result.extend(await agent.memory.build(memory_trace, conversation, extra))
            target = feed_conversation(conversation.channel_id, conversation.scene)
            result.extend(await self.plugin_sections(target, None, available_tools))
            result.append(message("system", extra))
            return result
        material_offsets = []

        def render_materials():
            return (materials or Materials()).render(
                ledger,
                conversation,
                self,
                agent.clock.now(),
                agent.config.get("context", {}),
                memory_trace,
                videos=images.videos if images else None,
                sources=Sharing(agent, conversation, partner, proactive).sources()
                if main_reply and not writing_feed
                else (),
                image_offsets=material_offsets
                if main_reply and images and agent.features.supports_images
                else None,
            )

        reference_index = len(result)
        if not main_reply and (reference := render_materials()):
            result.append(message("user", reference))
        groups = {}
        for row in ledger.rows("intent"):
            if row.get("split") and row["conversation_id"] == conversation.conversation_id:
                record = ledger.get("record", row["trace_id"])
                if self.visible(record, conversation):
                    groups.setdefault(row["split"]["group_id"], []).append(row)
        announced = {
            a.get("group_id") for a in ledger.rows("audit") if a["kind"] == "partial_group_context"
        }
        for group, rows in groups.items():
            if (
                group in announced
                or not any(r["status"] in {"sent", "unknown"} for r in rows)
                or all(r["status"] == "sent" for r in rows)
            ):
                continue
            if any(r["status"] in {"pending", "sending", "retry_wait"} for r in rows):
                continue
            parts = [
                f"第 {r['split']['index'] + 1} 段："
                + {"sent": "确定发出", "unknown": "不确定是否发出", "failed": "没有发出"}[
                    r["status"]
                ]
                for r in sorted(rows, key=lambda x: x["split"]["index"])
            ]
            result.append(message("system", "上次拆分消息：" + "；".join(parts)))
        memory_position = len(result)
        if mode:
            result.append(message("system", "当前模式：" + mode.name))
        result.extend(await self.plugin_sections(conversation, actor, available_tools))
        history = []
        visible_sources = {}
        for item in self.history_rows(ledger, conversation, {e.event_id for e in events}):
            content = self.history_content(ledger, item, render, voice)
            if catch_up and item.role == "user":
                visible_sources[item.key] = (item, content[1])
            history.append(content)
        history.sort(key=lambda row: row[0].at)
        limits = agent.config.get("context", {})
        if routing := getattr(agent, "routing", None):
            limits = {
                **limits,
                "max_chars": routing.budget("chat", limits.get("max_chars", 20_000)),
            }
        memory_query = "\n".join(
            [
                text_parts(voice.parts(e.event_id, e.message.parts, for_query=True))
                for e in events
                if e.message
            ]
            + [query for _, _, query, _ in history[-3:]]
        )
        if agent.memory_context:
            memory_messages = await agent.memory_context(conversation, actor)
        else:
            memory_messages = await agent.memory.build(
                memory_trace or "context",
                conversation,
                memory_query,
                **({"use": use} if use is not None else {}),
            )
        result[memory_position:memory_position] = memory_messages
        if main_reply:
            record = ledger.get("record", memory_trace)
            number = (
                conversation.kind == "group"
                and not proactive
                and (not record or record["kind"] != "task")
            )
            window = await self._main_window(
                ledger,
                conversation,
                events,
                history,
                voice,
                render,
                limits,
                images,
                catch_up,
                labels.refs,
                number=number,
                use=use,
            )
            if task_history is not None:
                task_history.start(window, labels.refs)
            reference = render_materials()
            if (
                images
                and agent.features.supports_images
                and agent.config.get("web_image_sharing", {}).get("sources")
            ):
                reference = previous_shares(
                    Sharing(agent, conversation, partner, proactive),
                    ledger,
                    events,
                    window.shown_keys,
                    reference,
                    material_offsets,
                )
            if images and images.video_links is not None and reference and materials:
                images.video_links.update(materials.links)
            if images and (images.videos or images.video_links):
                remaining = await run_sync(agent.ledger, agent.video.remaining)
                status = (
                    "可观看本次上下文中的视频链接" if images.video_links else "可观看本次编号的视频"
                )
                if remaining < 10:
                    status = "今天看视频的额度用完了"
                result[1] = message("system", capability_state + "\ncore_watch_video: " + status)
            if reference:
                result.insert(reference_index, message("user", reference))
            state = result[1:]
            reminder = agent.boundary.reminder(window.authors)
            if reminder:
                state.append(message("system", reminder))
            if number:
                state.append(message("system", REPLY_RULE))
            if window.targets:
                state.append(message("system", window.targets))
            if (
                number
                and events
                and not catch_up
                and not any(
                    e.addressed
                    and (e.addressed.mention or e.addressed.reply_to_self or e.addressed.name)
                    for e in events
                )
            ):
                state.append(
                    message(
                        "system",
                        "直接说你想说的，不要点破别人在叫谁、不替别人应声。"
                        "看完觉得这次不用说话，就什么都不写，不要写任何表示不回复的标记。",
                    )
                )
            if voice.needs_reminder(window.messages):
                state.append(message("system", VOICE_REMINDER))
            if window.has_media:
                if images is None:
                    state.append(message("system", MEDIA_REMINDER))
                else:
                    images.has_media = True
            if catch_up:
                state.append(message("system", catch_up.instructions))
            if extra:
                state.append(message("system", extra))
            internal = agent.config.get("names", {}).get("internal_scenes", ["owner_private"])
            if conversation.scene not in internal and any(
                event.addressed and event.addressed.name == "internal" for event in events
            ):
                state.append(
                    message("system", "这条消息用你的内部名字叫你。在这里不要说出这个名字。")
                )
            state[-1] = state[-1].model_copy(update={"cache_breakpoint": True})
            if material_offsets:
                images.register(state[reference_index - 1], material_offsets)
            return [
                message("system", persona).model_copy(update={"cache_breakpoint": True}),
                *window.messages,
                *state,
            ]
        kept, preceding = reply_history(history, events, catch_up, visible_sources, limits, labels)
        single_limit = limits.get("max_single_message_chars", 2000)
        reminder_position = len(result)
        authors = []
        has_media = False
        for item, content, shift, offsets in kept:
            if offsets.media_at is not None and shift + offsets.media_at < len(content):
                has_media = True
            history_msg = message(item.role, content)
            result.append(history_msg)
            if item.sender:
                authors.append(item.sender)
            if images:
                images.register(
                    history_msg,
                    [
                        (shift + pos, s)
                        for pos, s in offsets.images
                        if shift + pos + len("[图片]") <= len(content)
                    ],
                )
        if catch_up:
            result.append(message("system", catch_up.instructions))
            for item, earlier in preceding:
                authors.append(item.sender)
                content, _ = labels.line(
                    item.key, item.ref, "当时在聊的：" + earlier, limit=single_limit
                )
                result.append(message("user", content))
                if any(p["type"] in {"forward", "image"} for p in item.parts):
                    has_media = True
        for event in events:
            msg = event.message
            prefix = f"{msg.sender.role} {actor_label(msg.sender)}："
            if catch_up:
                local_time = msg.sent_at.astimezone(agent.clock.local_tz)
                prefix = f"[{local_time:%Y-%m-%d %H:%M:%S}] " + prefix
            prefix, _ = labels.line(event.event_id, msg.ref, prefix)
            parts = voice.parts(event.event_id, msg.parts)
            body, offsets = self.render_with_images(
                parts,
                media,
                event.event_id,
                event.received_at.isoformat(),
                0,
                prefix,
                render=render,
            )
            text = prefix + body
            if msg.reply_to:
                text += "\n引用：" + await self.quote(
                    msg.reply_to,
                    conversation,
                    authors,
                    ledger=ledger,
                    image_info=(offsets, media, text + "\n引用："),
                    render_parts=render,
                    voice=voice,
                )
            authors.append(msg.sender)
            result.append(message("user", text))
            if images:
                images.register(result[-1], offsets.images)
            has_media |= offsets.media_at is not None
        if voice.needs_reminder(result[reminder_position:]):
            result.insert(reminder_position, message("system", VOICE_REMINDER))
        if has_media:
            if images is None:
                result.insert(reminder_position, message("system", MEDIA_REMINDER))
            else:
                images.has_media = True
        reminder = agent.boundary.reminder(authors)
        if reminder:
            result.insert(reminder_position, message("system", reminder))
        if extra:
            result.append(message("system" if proactive else "user", extra))
        internal_scenes = agent.config.get("names", {}).get("internal_scenes", ["owner_private"])
        if conversation.scene not in internal_scenes and any(
            event.addressed and event.addressed.name == "internal" for event in events
        ):
            result.append(message("system", "这条消息用你的内部名字叫你。在这里不要说出这个名字。"))
        return result

    def history_content(self, ledger, item, render, voice):
        parts = [PART.validate_python(p) for p in item.parts]
        query_parts = parts
        if item.role == "user":
            query_parts = voice.parts(item.key, parts, for_query=True)
            parts = voice.parts(item.key, parts)
        text, offsets = self.render_with_images(
            parts,
            ledger.media,
            item.key,
            item.at,
            2,
            item.display_prefix,
            item.role == "assistant",
            deliveries=ledger.tables.get("deliveries"),
            sender=item.sender,
            render=render,
        )
        return item, item.display_prefix + text, item.prefix + text_parts(query_parts), offsets

    async def history_line(
        self,
        key,
        at,
        role,
        sender,
        body,
        ref,
        offsets,
        display_time,
        *,
        ledger,
        conversation,
        render,
        voice,
        current=False,
    ):
        source = ledger.inbound_by_id.get(key, {})
        quote_ref = (source.get("message") or {}).get("reply_to")
        quote_authors = []
        quote_start = None
        if quote_ref:
            body += "\n引用："
            quote_start = len(body)
            body += await self.quote(
                MessageRef.model_validate(quote_ref),
                conversation,
                quote_authors,
                ledger=ledger,
                image_info=(offsets, ledger.media, body),
                image_rank=1 if current else 2,
                render_parts=render,
                voice=voice,
            )
        intent = ledger.get("intent", key) if role == "assistant" else None
        task = (
            ledger.get("record", intent["trace_id"]) if intent and intent.get("task_id") else None
        )
        return Line(
            key,
            at,
            ledger.history_order(key),
            role,
            body,
            ref,
            sender,
            offsets.images,
            display_time,
            bool(source.get("historical")),
            quote_authors,
            quote_start,
            offsets.media_at,
            videos=offsets.videos,
            deferred_task=bool(task and history_time(task["created_at"]) < at),
        )

    async def append_task_history(self, snapshot, trace, conversation, *, number):
        agent = self.agent
        start = agent.kernel.history_starts.get(trace)
        if start is None:
            return
        history = snapshot.task_history
        cid = conversation.conversation_id
        previous = self.private_windows.get(cid)

        def read_new():
            ledger = agent.ledger
            record = ledger.get("record", trace)
            if not record or record["kind"] != "task":
                return None
            keys = (
                ledger.new_history_keys(conversation.conversation_id, trace, start) - history.seen
            )
            if not keys:
                return None
            tables = self._read_history_tables(conversation, [])
            if conversation.kind == "private":
                tables["snapshot_at"] = agent.clock.now().isoformat()
                tables["receipt_revision"], tables["new_receipts"] = ledger.visible_receipts_since(
                    cid,
                    previous.receipt_revision if previous else 0,
                    agent.config.get("context", {}).get("max_messages", 100),
                )
            return keys, tables

        new = await agent.kernel.persist(trace, read_new)
        if not new:
            return
        keys, tables = new
        history.seen.update(keys)
        ledger = LedgerSnapshot(tables)
        voice = VoiceProjection(ledger.media)
        render = partial(self.render_parts, names=tables["mention_names"])
        items = list(self.history_rows(ledger, conversation, (), keys=keys))
        if conversation.kind == "private":
            order = PrivateOrder(ledger, items, (), previous, tables["snapshot_at"], retry=False)
            items.sort(key=order.sort_key)
        else:
            items.sort(key=lambda item: (item.at, ledger.history_order(item.key)))
        lines = []
        for item in items[-20:]:
            _, body, _, offsets = self.history_content(ledger, item, render, voice)
            line = await self.history_line(
                item.key,
                item.at,
                item.role,
                item.sender,
                body,
                item.ref,
                offsets,
                item.display_time,
                ledger=ledger,
                conversation=conversation,
                render=render,
                voice=voice,
            )
            lines.append(line)
        history.append(
            snapshot,
            lines,
            agent.clock.local_tz,
            number=number,
            omitted=len(items) > len(lines),
            single=agent.config.get("context", {}).get("max_single_message_chars", 2000),
        )

    async def _main_window(
        self,
        ledger,
        conversation,
        events,
        history,
        voice,
        render,
        limits,
        images,
        catch_up,
        refs,
        *,
        number,
        use=None,
    ):
        line = partial(
            self.history_line,
            ledger=ledger,
            conversation=conversation,
            render=render,
            voice=voice,
        )
        zone = self.agent.clock.local_tz
        rows = []
        for item, body, _, offsets in history:
            rows.append(
                await line(
                    item.key,
                    item.at,
                    item.role,
                    item.sender,
                    body,
                    item.ref,
                    offsets,
                    item.display_time,
                )
            )
        batch = []
        for event in events:
            msg = event.message
            source = ledger.inbound_by_id.get(event.event_id, {})
            at = msg.sent_at if source.get("historical") else event.received_at
            at = history_time(at.isoformat())
            prefix = f"{msg.sender.role} {actor_label(msg.sender)}："
            parts = voice.parts(event.event_id, msg.parts)
            text, offsets = self.render_with_images(
                parts, ledger.media, event.event_id, at, 0, prefix, render=render, sender=msg.sender
            )
            batch.append(
                await line(
                    event.event_id,
                    at,
                    "user",
                    msg.sender,
                    prefix + text,
                    msg.ref.model_dump(mode="json"),
                    offsets,
                    datetime.fromisoformat(at),
                    current=True,
                )
            )
        private_order = None
        if conversation.kind == "private":
            private_order = PrivateOrder(
                ledger,
                rows,
                batch,
                self.private_windows.get(conversation.conversation_id),
                ledger.tables["snapshot_at"],
                retry=bool(catch_up and catch_up.retry),
            )
            rows.sort(key=private_order.sort_key)
            batch.sort(key=lambda row: row.position)
        else:
            rows.sort(key=lambda row: row.position)
        window = render_window(
            rows,
            batch,
            group=conversation.kind == "group",
            number=number,
            zone=zone,
            limits=limits,
            refs=refs,
            images=images,
            catch_up=catch_up,
        )
        if private_order is not None:
            remembered = private_order.remember(
                rows,
                batch,
                window.shown_keys,
                limits.get("max_messages", 100),
                ledger.tables["snapshot_revision"],
            )
            if use is None:
                self.remember_private(conversation.conversation_id, remembered)
            else:
                use.private_window = remembered
        return window
