"""OneBot v11 消息段与 SDK 消息的离线映射。"""

import base64
import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from clytie.sdk.types import (
    AudioPart,
    CardPart,
    EventEnvelope,
    FilePart,
    ForwardPart,
    ImagePart,
    LinkPart,
    MentionPart,
    Message,
    MessageRef,
    QuotePart,
    StickerPart,
    TextPart,
    UnknownPart,
    VideoPart,
)


def _number(value, *, signed=False):
    if type(value) is int:
        value = str(value)
    pattern = r"-?[0-9]+" if signed else r"[0-9]+"
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _raw(data):
    if not isinstance(data, dict):
        return None
    try:
        raw = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
        return raw if len(raw.encode("utf-8")) <= 4096 else None
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None


def _string(value):
    return value.strip() if isinstance(value, str) else ""


def _web_link(url):
    if not url or len(url) > 2000 or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def _share(data):
    raw = data.get("data") if isinstance(data, dict) else None
    try:
        card = json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        card = None
    if not isinstance(card, dict):
        return [UnknownPart(raw_type="json")], 1
    meta = card.get("meta")
    detail, url = {}, ""
    if isinstance(meta, dict):
        for key in ("news", "detail_1", "music"):
            if isinstance(meta.get(key), dict):
                detail = meta[key]
                url = _string(detail.get("qqdocurl" if key == "detail_1" else "jumpUrl"))
                break
    title = (_string(detail.get("title")) or _string(card.get("prompt")))[:100]
    if not title:
        return [UnknownPart(raw_type="json")], 0
    body = "\n".join(filter(None, (_string(detail.get("desc")), _string(detail.get("tag")))))
    parts = [CardPart(title=title, body=body[:300])]
    if _web_link(url):
        parts.append(LinkPart(url=url, title=title))
    return parts, 0


def _inbound_part(ctx, segment, expected, reference):
    if not isinstance(segment, dict) or not isinstance(segment.get("type"), str):
        return UnknownPart(raw_type="unknown"), 1
    kind, data = segment["type"], segment.get("data")
    if kind in {"file", "mface", "record"}:
        raw = _raw(data)
        if kind == "record":
            return AudioPart(raw_ref=raw), int(raw is None)
        if kind == "file":
            return FilePart(raw_ref=raw), int(raw is None)
        summary = data.get("summary") if isinstance(data, dict) else None
        identifier = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] if raw else "unknown"
        return StickerPart(
            sticker_id=f"mface:{identifier}",
            raw_ref=raw,
            summary=summary[:100] if isinstance(summary, str) else None,
        ), int(raw is None)
    unknown = UnknownPart(raw_type=kind)
    if not isinstance(data, dict):
        return unknown, 1
    if kind == "text" and isinstance(data.get("text"), str):
        return TextPart(text=data["text"]), 0
    if kind == "at":
        account = "all" if data.get("qq") == "all" else _number(data.get("qq"))
        if account is not None:
            return MentionPart(
                actor_id=ctx.identity.resolve_actor(account).actor_id,
                is_self=account == expected,
                everyone=account == "all",
            ), 0
    if kind in {"image", "video"}:
        raw = data.get("url")
        if not isinstance(raw, str) or not raw:
            raw = (data.get("file_id") if kind == "video" else None) or data.get("file")
        if isinstance(raw, str) and raw:
            cls = ImagePart if kind == "image" else VideoPart
            return cls(raw_ref=raw), 0
    if kind == "reply":
        identifier = _number(data.get("id"), signed=True)
        if identifier is not None:
            return QuotePart(
                message_ref=reference.model_copy(update={"platform_message_id": identifier})
            ), 0
    if kind == "face":
        identifier = _number(data.get("id"))
        if identifier is not None:
            return StickerPart(sticker_id=f"face:{identifier}"), 0
    return unknown, int(kind in {"text", "at", "image", "video", "reply", "face"})


def inbound_parts(ctx, segments, expected, reference, forwards, mention_accounts=None):
    """按映射后的下标记录待查询的段。转发没有当前会话的引用和身份。"""
    parts, count = [], 0
    for segment in segments:
        kind = segment.get("type") if isinstance(segment, dict) else None
        data = segment.get("data") if isinstance(segment, dict) else None
        if kind == "json":
            cards, malformed = _share(data)
            parts.extend(cards)
            count += malformed
            continue
        if kind == "forward":
            if isinstance(data, dict):
                forwards[len(parts)] = data
            else:
                count += 1
            parts.append(ForwardPart(status="unavailable"))
            continue
        if reference is None and kind == "at":
            data = data if isinstance(data, dict) else {}
            name = _string(data.get("name")).lstrip("@").strip()
            if data.get("qq") == "all":
                name = "全体成员"
            elif name == str(data.get("qq")):
                name = ""
            parts.append(TextPart(text="@" + (name or "某人")))
            continue
        if reference is None and kind == "reply":
            parts.append(UnknownPart(raw_type="reply"))
            continue
        part, malformed = _inbound_part(ctx, segment, expected, reference)
        if (
            mention_accounts is not None
            and isinstance(part, MentionPart)
            and not part.is_self
            and not part.everyone
        ):
            mention_accounts[len(parts)] = str(data["qq"])
        parts.append(part)
        count += malformed
    return parts, count


def normalize_event(ctx, payload, expected_account, *, mention_accounts=None, forwards=None):
    """丢弃不属于本账号的事件；畸形段单独计数，不下载媒体。"""
    if (
        isinstance(payload, dict)
        and payload.get("post_type") == "notice"
        and payload.get("notice_type") in {"group_increase", "group_decrease"}
    ):
        group = _number(payload.get("group_id"))
        actor = _number(payload.get("user_id"))
        if _number(payload.get("self_id")) != expected_account or group is None or actor is None:
            return None, 1
        conversation = ctx.identity.resolve_conversation("group", group)
        return EventEnvelope(
            event_id=f"{conversation.channel_id}:{uuid4().hex}",
            dedupable=False,
            type="conversation.notice",
            companion_id=ctx.companion_id,
            channel_id=conversation.channel_id,
            conversation=conversation,
            notice={
                "kind": "member_join"
                if payload["notice_type"] == "group_increase"
                else "member_leave",
                "actor_id": ctx.identity.resolve_actor(actor).actor_id,
            },
            received_at=ctx.clock.now(),
        ), 0
    if not isinstance(payload, dict) or payload.get("post_type") != "message":
        return None, 0
    kind = payload.get("message_type")
    if kind not in ("private", "group") or not isinstance(payload.get("message"), list):
        return None, 0
    account = _number(payload.get("self_id"))
    sender = _number(payload.get("user_id"))
    identifier = _number(payload.get("message_id"), signed=True)
    platform_id = _number(payload.get("group_id")) if kind == "group" else sender
    timestamp = payload.get("time")
    if (
        account != expected_account
        or sender is None
        or sender == expected_account
        or identifier is None
        or platform_id is None
        or type(timestamp) is not int
    ):
        return None, 0
    try:
        sent_at = datetime.fromtimestamp(timestamp, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None, 0
    channel = ctx.identity.resolve_actor(expected_account).channel_id
    conversation = ctx.identity.resolve_conversation(kind, platform_id)
    reference = MessageRef(
        channel_id=channel,
        conversation_id=conversation.conversation_id,
        platform_message_id=identifier,
    )
    parts, count = inbound_parts(
        ctx,
        payload["message"],
        expected_account,
        reference,
        forwards if forwards is not None else {},
        mention_accounts if kind == "group" else None,
    )
    return EventEnvelope(
        event_id=f"{channel}:{identifier}",
        type="conversation.message",
        companion_id=ctx.companion_id,
        channel_id=channel,
        conversation=conversation,
        message=Message(
            ref=reference,
            sender=ctx.identity.resolve_actor(sender),
            parts=parts,
            sent_at=sent_at,
            reply_to=next(
                (part.message_ref for part in parts if isinstance(part, QuotePart)), None
            ),
        ),
        received_at=ctx.clock.now(),
    ), count


async def encode_media(ctx, ref, kind, media_limits):
    try:
        info = await ctx.assets.info(ref.asset_id)
    except (KeyError, PermissionError, OSError):
        raise ValueError("invalid_request") from None
    if info != ref:
        raise ValueError("invalid_request")
    limit = media_limits.get(kind)
    if limit is None or info.size > limit["max_bytes"] or info.media_type not in limit["formats"]:
        raise ValueError("media_limit")
    try:
        content = await ctx.assets.read(info.asset_id)
    except (KeyError, PermissionError, OSError):
        raise ValueError("invalid_request") from None
    if len(content) > limit["max_bytes"]:
        raise ValueError("media_limit")
    if len(content) != info.size or hashlib.sha256(content).hexdigest() != info.asset_id:
        raise ValueError("invalid_request")
    return "base64://" + base64.b64encode(content).decode("ascii")


async def encode_parts(ctx, intent, media_limits, max_images_per_message=1):
    """完整编码后才交给发送器；无法编码的任一段会拒绝整个意图。"""
    segments = []
    image_count = image_bytes = 0
    parts = intent.parts
    if parts and intent.kind == "reply" and intent.target is not None:
        parts = [QuotePart(message_ref=intent.target), *parts]
    for part in parts:
        kind = part.type
        if kind == "text":
            data = {"text": part.text}
        elif kind == "mention":
            if part.everyone:
                raise ValueError("invalid_request")
            account = (
                ctx.identity.self_account()
                if part.is_self
                else ctx.identity.account_for(part.actor_id)
            )
            if _number(account) is None:
                raise ValueError("invalid_request")
            kind, data = "at", {"qq": account}
        elif kind == "quote":
            ref = part.message_ref
            if (
                ref.channel_id != intent.channel_id
                or ref.conversation_id != intent.conversation_id
                or _number(ref.platform_message_id, signed=True) is None
            ):
                raise ValueError("invalid_request")
            kind, data = "reply", {"id": ref.platform_message_id}
        elif kind == "sticker" and part.sticker_id.startswith("face:"):
            identifier = _number(part.sticker_id[5:])
            if identifier is None:
                raise ValueError("invalid_request")
            kind, data = "face", {"id": identifier}
        elif kind in {"image", "audio", "video"}:
            if part.asset is None:
                raise ValueError("invalid_request")
            if kind == "image":
                image_count += 1
                image_bytes += part.asset.size
                limit = media_limits.get(kind)
                if (
                    limit is None
                    or image_count > max_images_per_message
                    or image_bytes > limit["max_bytes"]
                ):
                    raise ValueError("media_limit")
            data = {"file": await encode_media(ctx, part.asset, kind, media_limits)}
            kind = "record" if kind == "audio" else kind
        else:
            raise ValueError("invalid_request")
        segments.append({"type": kind, "data": data})
    if not segments:
        raise ValueError("invalid_request")
    return segments
