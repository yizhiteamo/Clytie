"""Current commissions and the conversation updates appended between tool rounds."""

from dataclasses import dataclass, field
from datetime import datetime

from clytie.kernel.ledger import EXEC_TERMINAL
from clytie.sdk.types import Actor

from . import link_video
from .chat_time import history_stamp
from .image_context import MEDIA_REMINDER
from .policy import actor_label
from .reply_references import LABEL_COUNT
from .reply_window import chat

HEADING = "你做这件事期间，会话里又聊了这些："


def current_tasks(context, ledger, conversation, catalog, hidden_tools):
    active = [
        row
        for row in ledger.rows("record")
        if row["kind"] == "task"
        and row["conversation_id"] == conversation.conversation_id
        and row["channel_id"] == conversation.channel_id
        and (row["exec_status"] not in EXEC_TERMINAL or row["delivery_status"] == "pending")
        and context.visible(row, conversation)
    ]
    if not active:
        return ""
    active.sort(key=lambda r: datetime.fromisoformat(r.get("claimed_at") or r["created_at"]))
    names = {
        entry.key: entry.name
        for entry in catalog.entries
        if not entry.plugin_level and entry.key not in hidden_tools
    }
    now = context.agent.clock.now()
    lines = ["进行中的委托"]
    for row in active[:5]:
        name = names.get(row["tool"], "委托")
        who = actor_label(Actor.model_validate(row["requester"])) if row["requester"] else "你自己"
        who = " ".join(who.splitlines())
        status = "排队中"
        if row.get("deadline"):
            at = row.get("slot_acquired_at") or row.get("claimed_at") or row["created_at"]
            minutes = max(0, int((now - datetime.fromisoformat(at)).total_seconds() // 60))
            status = f"已做 {minutes} 分钟"
        lines.append(f"{row['task_id']} · {name} · {who} · {status}")
    if len(active) > 5:
        lines.append(f"另有 {len(active) - 5} 条")
    return "\n".join(lines)


@dataclass
class TaskHistory:
    seen: set = field(default_factory=set)
    previous_time: datetime | None = None
    next_label: int = 1
    message_ids: dict = field(default_factory=dict)

    def start(self, window, refs):
        self.seen.update(window.shown_keys)
        self.previous_time = window.last_time
        self.next_label = max((int(n) for n in refs), default=0) + 1

    def append(self, snapshot, selected, zone, *, number, omitted, single):
        if not selected:
            return
        # Only displayed lines consume numbers. Dropping the oldest line can
        # change both the next label and the timestamp on the new first line.
        single = min(2000, single)
        for start in range(len(selected)):
            previous = self.previous_time
            next_label = self.next_label
            image_numbers = snapshot.images.numbers.copy()
            videos = snapshot.images.videos
            registered = videos.copy() if videos is not None else None
            kept = []
            added_links = set()
            size = 0
            clipped = False
            has_media = False
            for item in selected[start:]:
                label = ""
                if number and item.ref and next_label <= LABEL_COUNT:
                    label = f"[#{next_label}] "
                    next_label += 1
                lead = label + history_stamp(
                    item.display_time, previous, zone, historical=item.historical
                )
                previous = item.display_time
                offsets = [(len(lead) + offset, slot) for offset, slot in item.offsets]
                selected_videos = [(len(lead) + pos, key, slot) for pos, key, slot in item.videos]
                body, positions = snapshot.images.history_placeholders(
                    lead + item.body, offsets, image_numbers, selected_videos, registered, single
                )
                clipped |= len(body) > single
                text = body[:single]
                size += len(text)
                if size > 2000:
                    break
                if item.media_at is not None and len(lead) + item.media_at < single:
                    has_media = True
                if snapshot.images.video_links is not None:
                    added_links.update(link_video.urls(body, single))
                kept.append((chat(item.role, text), positions, item.key))
            else:
                break
        if videos is not None:
            videos.update(registered)
        if snapshot.images.video_links is not None:
            snapshot.images.video_links.update(added_links)
        self.next_label = next_label
        self.previous_time = previous
        note = HEADING + ("\n更早的省略了" if omitted or start or clipped else "")
        if has_media and not snapshot.media_reminded:
            note += "\n" + MEDIA_REMINDER
            snapshot.media_reminded = True
        snapshot.messages.append(chat("system", note))
        for msg, positions, key in kept:
            for end, slot, n in positions:
                if end <= len(msg.parts[0].text) and slot.key not in snapshot.images.slots:
                    snapshot.images.history_images[slot.key] = slot
                    snapshot.images.slots[slot.key] = slot
                    snapshot.images.numbers[slot.key] = n
            snapshot.messages.append(msg)
            self.message_ids[id(msg)] = (
                key,
                sum(end <= len(msg.parts[0].text) for end, _, _ in positions),
            )
