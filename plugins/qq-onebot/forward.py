"""合并转发只在交出事件前展开，协议端的编号和原始消息不进入 SDK。"""

from dataclasses import dataclass
from datetime import datetime, timezone

from clytie.sdk.types import ForwardedMessage, ForwardPart

from .mapping import _string, inbound_parts


@dataclass
class _Budget:
    rows: int = 50
    chars: int = 3000
    images: int = 30

    def take(self, parts):
        chars = images = 0
        for part in parts:
            if part.type == "text":
                chars += len(part.text)
            elif part.type == "card":
                chars += len(part.title) + len(part.body)
            elif part.type == "link":
                # 这里只生成紧随卡片的同标题链接。
                chars += len(part.url)
            elif part.type == "sticker":
                chars += len(part.summary or "")
            elif part.type == "image":
                images += 1
        if not self.rows or chars > self.chars or images > self.images:
            return False
        self.rows -= 1
        self.chars -= chars
        self.images -= images
        return True


def _row(row):
    if not isinstance(row, dict):
        raise ValueError
    if row.get("type") == "node":
        sender = row.get("data")
        if not isinstance(sender, dict):
            raise ValueError
        segments = sender.get("content")
        if isinstance(segments, str):
            # 不把可能内嵌账号的 CQ 码当成普通正文。
            if "[CQ:" in segments:
                raise ValueError
            segments = [{"type": "text", "data": {"text": segments}}]
    else:
        sender = row.get("sender", {})
        segments = row.get("message")
    if not isinstance(segments, list) or not isinstance(sender, dict):
        raise ValueError
    timestamp = row.get("time")
    sent_at = None
    if type(timestamp) is int:
        sent_at = datetime.fromtimestamp(timestamp, timezone.utc)
    name = _string(sender.get("nickname"))
    if name.lstrip("@").strip() == str(sender.get("user_id", row.get("user_id", ""))):
        name = ""
    return name[:64] or None, sent_at, segments


async def _fetch(channel, identifier, deadline, cancel):
    remaining = deadline - channel.ctx.clock.monotonic()
    if not identifier or remaining <= 0 or channel.state().status != "online":
        return None
    reply = await channel._request(
        "get_forward_msg", {"id": identifier}, cancel, timeout_s=remaining
    )
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        return None
    data = reply.get("data")
    if isinstance(data, dict):
        # NapCat 返回消息事件列表，OneBot v11 标准返回 node 数组。
        return data.get("messages", data.get("message"))
    return None


async def _expand(channel, data, deadline, cancel, budget, depth):
    identifier = _string(data.get("id"))
    rows = data.get("content")
    if depth == 3:
        if isinstance(rows, list):
            return ForwardPart(status="ok", total=len(rows))
        if rows is None and identifier:
            return ForwardPart(status="ok")
        return ForwardPart(status="unavailable")
    if rows is None or (rows == [] and identifier):
        rows = await _fetch(channel, identifier, deadline, cancel)
    if not isinstance(rows, list):
        return ForwardPart(status="unavailable")
    # 先给本层的消息各自留出完整额度，再用余额按出现顺序展开下一层。
    pending = []
    before = budget.rows, budget.chars, budget.images
    try:
        for row in rows[: budget.rows]:
            name, sent_at, segments = _row(row)
            nested = {}
            parts, _ = inbound_parts(channel.ctx, segments, None, None, nested)
            if not budget.take(parts):
                break
            pending.append((name, sent_at, parts, nested))
    except (ValueError, OverflowError, OSError):
        # 整段无效，已暂扣的额度留给同层后续的转发。
        budget.rows, budget.chars, budget.images = before
        return ForwardPart(status="unavailable")
    messages = []
    for name, sent_at, parts, nested in pending:
        for index, child in nested.items():
            parts[index] = await _expand(channel, child, deadline, cancel, budget, depth + 1)
        messages.append(ForwardedMessage(sender_name=name, sent_at=sent_at, parts=parts))
    return ForwardPart(status="ok", total=len(rows), messages=messages)


async def with_forwards(channel, event, forwards, cancel):
    if not forwards:
        return event
    clock = channel.ctx.clock
    start = clock.monotonic()
    parts = list(event.message.parts)
    for index, data in forwards.items():
        parts[index] = await _expand(channel, data, start + 5, cancel, _Budget(), 1)
    channel.ctx.log.info(
        "qq.forward",
        segments=len(forwards),
        messages=sum(len(parts[i].messages) for i in forwards),
        unavailable=sum(parts[i].status == "unavailable" for i in forwards),
        elapsed_ms=int((clock.monotonic() - start) * 1000),
    )
    return event.model_copy(update={"message": event.message.model_copy(update={"parts": parts})})
