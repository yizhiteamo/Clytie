"""写动态的内部上下文、主人工具和共同的发布前检查。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import Field

from clytie.assets.web_cache import encode
from clytie.kernel.feed import FeedIntent
from clytie.sdk.types import ToolResult, ToolSpec

from .context import message
from .image_inputs import InvalidImageInput, resolve_image_inputs
from .policy import PRIVATE_MEMORY_HIT, reanswer_instruction
from .web_sharing import wire_ref

POST_ERRORS = {
    "not_admitted",
    "feed_rewrite_failed",
    "feed_too_long",
    "outbound_blocked",
    "empty_text",
}

INSTRUCTION = (
    "这次是你要发在社交平台上的动态，所有人都能看到，不是在和谁聊天。"
    "写你自己生活里的事、想法或看到的东西，可以配自己画的图；不提主人和别人的私事，"
    "不提私聊里的内容。正文就是你写的文字；没什么想发的，可以不发。"
)


def writing_instruction(max_images):
    return INSTRUCTION + f"这次最多配 {max_images} 张图；画漫画时，页数不要超过这个数。"


@dataclass(frozen=True)
class FeedScene:
    scene: str
    channel_id: str
    conversation_id: None = None
    kind = "group"


def tool_specs(max_images):
    return [
        ToolSpec(
            name="core_post_feed",
            description="只在主人明确要你发动态时使用，图片用当前上下文中的编号。",
            when_not_to_use="没有收到主人明确的发布要求。",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {
                    "text": {"type": "string", "minLength": 1},
                    "images": {
                        "type": "array",
                        "maxItems": max_images,
                        "uniqueItems": True,
                        "items": {"type": "integer", "minimum": 1},
                    },
                },
            },
        ),
        ToolSpec(
            name="core_delete_feed",
            description="主人明确要求时，删除最近的动态列表中对应编号的动态。",
            when_not_to_use="没有明确的删除要求或列表中没有该编号。",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["number"],
                "properties": {"number": {"type": "integer", "minimum": 1, "maximum": 5}},
            },
        ),
    ]


def audit(ledger, trace, kind, **facts):
    with ledger.transaction():
        ledger.audit(kind, trace_id=trace, **facts)


async def prepare_post(
    agent, trace, text, assets, token, *, writing_context=None, prior_adjustment=False
):
    if not text.strip():
        raise ValueError("empty_text")
    config = agent.config["feed"]
    delivery = agent.kernel.delivery
    account, visibility = config["account"], config["visibility"]
    if not delivery.feed_allowed(account, visibility):
        raise ValueError("not_admitted")
    features = delivery.channels[account].features().feed
    limit = min(config["max_chars"], features.max_chars)
    target = FeedScene(config["scene"], account)

    async def rewrite(instruction, body=None):
        messages = (
            list(writing_context)
            if writing_context is not None
            else [
                message("system", agent.persona.render(target.scene)),
                message("system", writing_instruction(features.max_images)),
            ]
        )
        messages.append(message("system", instruction))
        if body is not None:
            messages.append(message("user", body))
        turn = await agent.generate(
            trace, messages, [], target, token, rewrite=True, prior_adjustment=prior_adjustment
        )
        if turn.finish != "stop":
            raise ValueError("feed_rewrite_failed")
        cleaned, control = await agent.clean_outbound_text(trace, turn.text or "", "feed")
        if control:
            raise ValueError("empty_text")
        if not cleaned.strip():
            raise ValueError("feed_rewrite_failed")
        return cleaned.strip()

    initial = []

    async def check(body, *, rewritten=False):
        categories = []
        hits = await agent.outbound.check(
            body, target.scene, rewrite=rewritten, categories=categories
        )
        accounts = [
            entry.get("account")
            for key, person in agent.instance.get("people", {}).items()
            if not key.startswith("x-") and isinstance(person, Mapping)
            for entry in person.get("accounts", [])
            if isinstance(entry, Mapping)
        ]
        for word in ("@", "＠", *(str(a) for a in accounts if a)):
            if word in body and word not in hits.get("privacy", ()):
                if "private_memory" not in categories:
                    hits.setdefault("privacy", []).append(word)
                if "account" not in categories:
                    categories.append("account")
        if hits or initial:
            if not initial:
                initial.extend(categories)
            await agent.kernel.persist(
                trace,
                partial(audit, agent.ledger),
                trace,
                "feed.outbound",
                initial_outbound_categories=initial,
                outbound_categories=list(hits),
            )
        if "prompt_echo" in categories:
            raise ValueError("outbound_blocked")
        return hits

    async def correct(body, hits):
        if PRIVATE_MEMORY_HIT in hits.get("privacy", ()):
            if writing_context is None:
                raise ValueError("outbound_blocked")
            body = await rewrite(reanswer_instruction(hits, "围绕原话题重写动态"))
        else:
            body = await rewrite(
                "仅改掉以下内容，保持原意和语气；只返回动态正文："
                + json.dumps(hits, ensure_ascii=False),
                body,
            )
        if "privacy" in await check(body, rewritten=True):
            raise ValueError("outbound_blocked")
        return body

    text = text.strip()
    hits = await check(text)
    if hits:
        text = await correct(text, hits)
    if len(text) > limit:
        text = await rewrite(f"保持原意，将动态正文缩短到 {limit} 字以内。只返回正文。", text)
        if len(text) > limit:
            raise ValueError("feed_too_long")
        shortened_hits = await check(text, rewritten=True)
        if shortened_hits and not hits:
            text = await correct(text, shortened_hits)
        elif "privacy" in shortened_hits:
            raise ValueError("outbound_blocked")
        if len(text) > limit:
            raise ValueError("feed_too_long")
    selected = assets[: features.max_images]
    await agent.kernel.persist(
        trace,
        partial(audit, agent.ledger),
        trace,
        "feed.prepared",
        chars=len(text),
        images=len(selected),
        omitted=len(assets) - len(selected),
    )
    return FeedIntent(
        intent_id=uuid4().hex,
        trace_id=trace,
        companion_id=agent.cid,
        channel_id=account,
        visibility=visibility,
        parts=[{"type": "text", "text": text}, *({"type": "image", "asset": a} for a in selected)],
    )


class CachedFeedIntent(FeedIntent):
    web_images: tuple = Field(exclude=True)
    payloads: tuple = Field(exclude=True)


async def owner_tool(agent, trace, actor, call, images, token, *, prior_adjustment=False):
    config = agent.config.get("feed")
    delivery = agent.kernel.delivery

    def result(status, code):
        return ToolResult(
            call_id=call.call_id,
            status=status,
            content=code,
            data={},
            error={"code": code, "message": ""} if status != "ok" else None,
        )

    if (
        not config
        or actor is None
        or actor.role != "owner"
        or actor.actor_id != agent.admission.owner
        or agent.shutting_down
        or not delivery.feed_allowed(config["account"], config["visibility"])
    ):
        return result("denied", "not_admitted")
    intent_id = uuid5(NAMESPACE_URL, f"clytie/{trace}/{call.tool}/{call.call_id}").hex
    delete_target = (
        images.feed_refs.get(call.arguments["number"])
        if call.tool == "core_delete_feed" and images
        else None
    )
    previous = await agent.kernel.persist(trace, agent.ledger.intents, trace)
    for row in previous:
        if row["intent_id"] == intent_id or (
            row["kind"] == "feed"
            and row["status"] == "unknown"
            and row.get("delete_target") == delete_target
            and (call.tool == "core_post_feed" or delete_target is not None)
        ):
            status = row["status"]
            return result("ok" if status == "sent" else "error", status)
    if call.tool == "core_delete_feed":
        original = (
            await agent.kernel.persist(trace, agent.ledger.get, "intent", delete_target)
            if delete_target
            else None
        )
        if (
            not original
            or original["channel_id"] != config["account"]
            or original.get("deleted_at")
            or not original.get("post_id")
        ):
            return result("error", "invalid_number")
        intent = FeedIntent(
            intent_id=intent_id,
            trace_id=trace,
            companion_id=agent.cid,
            channel_id=config["account"],
            visibility=config["visibility"],
            delete_target=delete_target,
            post_id=original["post_id"],
        )
    else:
        try:
            numbers = call.arguments.get("images", ())
            assets = []
            cached = []
            if numbers:
                inputs = await resolve_image_inputs(
                    images,
                    numbers,
                    agent.ledger,
                    agent.host.asset_store,
                    agent.cid,
                    agent.image_fetcher,
                    token,
                )
                by_number = {images.numbers[key]: slot for key, slot in images.slots.items()}
                for n, grant in zip(numbers, inputs, strict=True):
                    slot = by_number[n]
                    if slot.cache:
                        body = await grant.read()
                        # A post has one leading text part, followed by its photos.
                        cached.append(
                            (dict(**encode(slot.cache), part_index=len(assets) + 1), body)
                        )
                        assets.append(wire_ref(slot.cache, body))
                    else:
                        assets.append(slot.asset)
            text, _ = await agent.clean_outbound_text(trace, call.arguments["text"], "feed")
            intent = await prepare_post(
                agent, trace, text, assets, token, prior_adjustment=prior_adjustment
            )
            intent = intent.model_copy(
                update={"context_images": bool(numbers), "intent_id": intent_id}
            )
            kept = [(meta, body) for meta, body in cached if meta["part_index"] < len(intent.parts)]
            if kept:
                metadata, payloads = zip(*kept)
                intent = CachedFeedIntent(
                    **intent.model_dump(), web_images=metadata, payloads=payloads
                )
                agent.kernel.finalizations[trace].web_intents[intent_id] = intent
        except InvalidImageInput:
            return result("error", "invalid_image_number")
        except ValueError as exc:
            code = str(exc) if str(exc) in POST_ERRORS else "feed_failed"
            await agent.kernel.persist(
                trace, partial(audit, agent.ledger), trace, "feed.blocked", reason=code
            )
            return result("error", code)
    token.raise_if_cancelled()
    await agent.kernel.persist(trace, agent.ledger.register_intents, trace, [intent])
    status = await delivery.send_one(
        intent.intent_id, finalization=agent.kernel.finalizations.get(trace)
    )
    return result("ok" if status == "sent" else "error", status)
