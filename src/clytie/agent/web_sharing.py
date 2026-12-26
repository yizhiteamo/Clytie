"""Per-reply web image selection. The model supplies numbers, never asset IDs."""

import asyncio
import hashlib
import re
from functools import partial
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from pydantic import Field

from clytie.abilities import scope_allows_role
from clytie.assets.web_cache import Grant, encode
from clytie.backup.coordination import run_sync
from clytie.sdk.types import AssetRef, DeliveryIntent, ToolResult, ToolSpec

from . import link_video
from .delivery_parts import asset_part_groups

FRAME_NOTICE = "动图仅发送静态首帧。"

SHARE = ToolSpec(
    name="core_share_web_images",
    description="用当前图号选择一到四张这次看过的网页图，随最终回复发出。每次提交完整列表并替换之前的选择。重发先用 core_view_image 重新看图。",
    when_not_to_use="只读网页、出处不清、未看到图片、普通聊天图或作品时不用。",
    parameters={
        "type": "object",
        "properties": {
            "numbers": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "uniqueItems": True,
                "items": {"type": "integer", "minimum": 1},
            }
        },
        "required": ["numbers"],
        "additionalProperties": False,
    },
)


def allowed(agent, actor, conversation, pid, tool, proactive=False):
    sharing = agent.config.get("web_image_sharing", {})
    if not actor or not any(
        (s["plugin"], s["tool"]) == (pid, tool) for s in sharing.get("sources", ())
    ):
        return False
    scope = sharing.get("scope", {})
    return (
        scope_allows_role(scope, actor.role, conversation.kind)
        and (actor.role == "owner" or actor.actor_id not in scope.get("exclude", ()))
        and agent.scope_allows(actor, SHARE.name, conversation)
        and (not proactive or tool in agent.config.get("proactive", {}).get("tools", {}))
        and not agent.reason(actor, tool, conversation)
        and any(
            r.key == tool and r.plugin_id == pid and r.declaration.get("light")
            for r in agent.host.registrations(agent.cid, "tool")
        )
    )


def source_url(url):
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or any(c.isspace() or c == "\\" for c in url)
        ):
            return None
        # Preserve page identifiers, but never forward credentials or signed queries.
        query = urlencode(
            [
                (k, v)
                for k, v in parse_qsl(parsed.query)
                if re.fullmatch(r"(?:id|page|p|v|article_id|post_id)", k, re.I)
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", v)
            ]
        )
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))
    except ValueError:
        return None


def clean_links(text, sources, refused):
    sensitive = set(
        "token secret pass password passwd pwd sig sign signature auth authorization "
        "credential key bearer jwt session sid accesstoken authtoken apikey".split()
    )

    def private_parameter(pair):
        name = unquote_plus(pair.partition("=")[0])
        words = re.split(r"[-_.]|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", name)
        return any(word.lower() in sensitive for word in words)

    def location(url):
        parsed = urlsplit(url)
        query = "&".join(pair for pair in parsed.query.split("&") if not private_parameter(pair))
        return parsed.netloc.lower(), parsed.path or "/", query

    known = {location(url) for raw in sources if (url := link_video.normalize(raw))}

    def replace(match):
        address = link_video.normalize(match[0])
        if not address:
            return "[网页]"
        key = location(address)
        if key not in known:
            return match[0]
        safe = None if refused else urlsplit(address)._replace(query=key[2], fragment="").geturl()
        return (safe or "[网页]") + match[0][len(address) :]

    return link_video.URL.sub(replace, text)


def model_grants(agent, route, selected):
    reads = route.reads = set()

    async def read(slot):
        return await asyncio.to_thread(agent.host.asset_store.web_cache.read, slot.cache)

    return {
        ref.asset_id: Grant(ref, partial(read, slot), partial(reads.add, slot.key))
        for ref in selected
        if (slot := route.web.get(ref.asset_id)) is not None and slot.asset == ref
    }


def sources(get, visible, conversation, slots):
    result = []
    for slot in slots:
        key, index = slot.key
        inv = get("invocation", key)
        if not inv or not inv.get("web_shareable") or inv["status"] != "ok":
            return []
        record = get("record", inv["trace_id"])
        if (
            not record
            or record["conversation_id"] != conversation.conversation_id
            or record["channel_id"] != conversation.channel_id
            or not visible(record, conversation)
        ):
            return []
        refs = inv.get("web_images", ())
        if index >= len(refs) or refs[index] != encode(slot.cache):
            return []
        url = source_url(inv["result"]["material"]["url"])
        if not url:
            return []
        result.append(
            (
                inv["plugin_id"],
                inv["tool"],
                dict(
                    **refs[index],
                    invocation_id=key,
                    offset=index,
                    url=url,
                    first_frame=slot.animated,
                ),
            )
        )
    return result


async def choose(agent, trace, conversation, actor, proactive, images, call, available, token):
    def result(message, selected=None):
        return (
            ToolResult(
                call_id=call.call_id,
                status="ok" if selected else "error",
                content=message,
                data={},
                error=None if selected else {"code": "invalid_request", "message": message},
            ),
            selected or [],
        )

    if images.refused:
        return result("本次回复不能再分享网页图片或直链。")
    numbers = call.arguments.get("numbers")
    if not (
        available
        and set(call.arguments) == {"numbers"}
        and isinstance(numbers, (list, tuple))
        and 1 <= len(numbers) <= 4
        and all(type(n) is int and n > 0 for n in numbers)
        and len(set(numbers)) == len(numbers)
    ):
        return result("请重新选择一到四个不同的可分享网页图号。")
    lookup = {images.numbers[k]: s for k, s in images.slots.items() if s.cache and k in images.seen}
    if any(n not in lookup for n in numbers):
        return result("请先用 core_view_image 查看本次还未读到的网页图，不能选择其他图片。")
    slots = [lookup[n] for n in numbers]
    cache = agent.host.asset_store.web_cache
    try:
        raw = [await asyncio.to_thread(cache.read, s.cache) for s in slots]
    except (ValueError, KeyError, OSError):
        return result("网页缓存已清理或过期，需要时请重读原链接。")
    if await agent.admission.checked_reason(conversation, actor):
        return result("当前会话不可分享。")
    read_sources = partial(sources, agent.ledger.get, agent.context.visible)
    finalization = agent.kernel.finalizations.get(trace)
    read = finalization.read if finalization is not None else partial(run_sync, agent.ledger)
    rows = await read(read_sources, conversation, slots)
    token.raise_if_cancelled()
    if not rows or not all(
        allowed(agent, actor, conversation, pid, tool, proactive) for pid, tool, _ in rows
    ):
        return result("网页来源或资料已不可分享。")
    limits = (
        agent.kernel.delivery.channels[conversation.channel_id].features().media_limits.get("image")
    )
    selected = []
    for slot, (_, _, source), body in zip(slots, rows, raw, strict=True):
        ref = slot.cache
        if (
            not cache.available(ref)
            or not limits
            or ref.size > limits["max_bytes"]
            or ref.media_type not in limits["formats"]
        ):
            return result("图片已过期或不符合当前平台的图片限制。")
        wire = wire_ref(ref, body)
        selected.append((wire, source, body))
    return result("已选择，随最终回复发出。", selected)


def wire_ref(ref, body):
    return AssetRef(
        asset_id=hashlib.sha256(body).hexdigest(),
        size=ref.size,
        media_type=ref.media_type,
        origin="web_cache",
    )


class WebIntentRecord(DeliveryIntent):
    web_images: tuple[dict, ...]


class WebIntent(DeliveryIntent):
    web_images: tuple = Field(exclude=True)
    payloads: tuple = Field(exclude=True)

    def for_ledger(self):
        # Only delivery needs the bytes. The storage snapshot must retain the sources.
        return WebIntentRecord(**self.model_dump(), web_images=self.web_images)


def append_images(agent, record, intents, kind, selection):
    features = agent.kernel.delivery.channels[record["channel_id"]].features()
    remaining = iter(selection)
    attached = {}
    for parts in asset_part_groups([ref for ref, _, _ in selection], features):
        items = [next(remaining) for _ in parts]
        if any(source["first_frame"] for _, source, _ in items):
            parts = [{"type": "text", "text": FRAME_NOTICE}, *parts]
        intent = agent.intent(record, parts, kind=kind)
        attached[intent.intent_id] = items
        intents.append(intent)
    return attached


def bind_sources(intents, attached):
    output = []
    for intent in intents:
        items = attached.get(intent.intent_id)
        if items:
            indices = [i for i, part in enumerate(intent.parts) if part.type == "image"]
            metadata = []
            for i, (ref, source, _) in zip(indices, items, strict=True):
                if intent.parts[i].asset != ref:
                    raise ValueError("web_images_changed")
                metadata.append(dict(source, part_index=i))
            intent = WebIntent(
                **intent.model_dump(),
                web_images=tuple(metadata),
                payloads=tuple(b for _, _, b in items),
            )
        output.append(intent)
    return output
