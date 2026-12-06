"""B3d: model-only placeholders over real ledger history and quotes."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from clytie.agent.context import Context
from clytie.agent.image_context import ImageContext
from clytie.agent.judgment import AttentionJudgments
from clytie.agent.policy import actor_label, fast_cancel, text_parts
from clytie.sdk.types import (
    AudioPart,
    CardPart,
    DeliveryIntent,
    FilePart,
    ImagePart,
    LinkPart,
    MentionPart,
    MessageRef,
    QuotePart,
    Receipt,
    StickerPart,
    TextPart,
    UnknownPart,
    VideoPart,
)

from .test_agent import event, finish, make_agent
from .test_agent_judgment import FACTS

RAW = "fictional-opaque-media-ref"
REF = MessageRef(
    channel_id="fake", conversation_id="owner_private", platform_message_id="fictional-quoted"
)
CASES = [
    (ImagePart(raw_ref=RAW), "[图片]"),
    (
        StickerPart(sticker_id="fictional-sticker", raw_ref=RAW, summary="虚构微笑"),
        "[表情：虚构微笑]",
    ),
    (StickerPart(sticker_id="fictional-sticker", raw_ref=RAW), "[表情]"),
    (MentionPart(actor_id="fictional-self", is_self=True), "[@你]"),
    (MentionPart(actor_id="fictional-owner", is_self=False), "[@主人]"),
    (MentionPart(actor_id="fictional-other", is_self=False), "[@fictional-other（昵称：）]"),
    (AudioPart(raw_ref=RAW), "[语音]"),
    (VideoPart(raw_ref=RAW), "[视频]"),
    (FilePart(raw_ref=RAW), "[文件]"),
    (QuotePart(message_ref=REF), "[引用]"),
    (UnknownPart(raw_type="fictional-unknown"), "[不支持的消息]"),
]


def with_parts(incoming, parts):
    return incoming.model_copy(
        update={"message": incoming.message.model_copy(update={"parts": parts})}
    )


def save_outbound(agent, conversation, parts, status):
    record = agent.ledger.open_record(conversation=conversation)
    intent = DeliveryIntent(
        intent_id=uuid4().hex,
        companion_id=agent.cid,
        conversation_id=conversation.conversation_id,
        channel_id=conversation.channel_id,
        kind="reply",
        parts=parts,
        trace_id=record["trace_id"],
    )
    agent.ledger.seal(record["trace_id"], "ok", [intent])
    attempt = agent.ledger.begin_attempt(intent.intent_id)
    receipt = Receipt(
        intent_id=intent.intent_id,
        status=status,
        at=agent.clock.now(),
        platform_message_id="fictional-out",
    )
    agent.ledger.record_receipt(intent.intent_id, attempt, receipt)
    return MessageRef(
        channel_id=conversation.channel_id,
        conversation_id=conversation.conversation_id,
        platform_message_id=receipt.platform_message_id,
    )


@pytest.mark.parametrize("part,placeholder", CASES)
@pytest.mark.parametrize("status", ["sent", "unknown"])
async def test_placeholders_current_history_and_both_quote_directions(
    tmp_path, part, placeholder, status
):
    agent, _, _ = await make_agent(tmp_path)
    agent.instance["people"]["fictional-owner"] = {"role": "owner", "accounts": []}
    try:
        previous = with_parts(event(agent, ""), [part])
        agent.ledger.claim_inbound(previous)
        agent.ledger.ignore(previous.event_id)
        agent.clock.advance(1)
        ref = save_outbound(agent, previous.conversation, [part], status)
        agent.clock.advance(1)
        current = with_parts(event(agent, "", reply_to=previous.message.ref), [part])
        queries = []

        async def memory(trace, conversation, query):
            queries.append(query)
            return []

        agent.memory.build = memory
        context = await agent.context.build(
            current.conversation, current.message.sender, [current], ""
        )
        texts = [text_parts(m.parts) for m in context]
        label = f"owner {actor_label(previous.message.sender)}："
        assert label + placeholder in texts
        assert ("[不确定是否发出]" if status == "unknown" else "") + placeholder in texts
        assert texts[-1] == label + placeholder + "\n引用：" + placeholder
        assert await agent.context.quote(ref, current.conversation) == placeholder
        assert queries == [
            "\n".join(
                [
                    text_parts([part]),
                    label + text_parts([part]),
                    ("[不确定是否发出]" if status == "unknown" else "") + text_parts([part]),
                ]
            )
        ]
        assert RAW not in "\n".join(texts)
        assert "fictional-self" not in "\n".join(texts)
        assert "fictional-owner" not in "\n".join(texts)
    finally:
        await finish(agent)


async def test_mixed_parts_preserve_order_and_text_only_policy(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        parts = [
            TextPart(text="fictional start"),
            ImagePart(raw_ref=RAW),
            TextPart(text="fictional end"),
            LinkPart(url="https://example.invalid", title="link"),
            CardPart(title="card", body="body"),
        ]
        incoming = with_parts(event(agent), parts)
        await agent.receive(incoming)
        await agent.drain()
        (current,) = [m for m in model.requests[0].messages if m.role == "user"]
        text = text_parts(current.parts)
        assert (
            "fictional start\n[图片]\nfictional end\n[链接：link https://example.invalid]\ncard\nbody"
            in text
        )
        assert text_parts(parts) == "fictional start\n\nfictional end\nlink\ncard\nbody"
        assert (
            fast_cancel(
                with_parts(incoming, [TextPart(text="取消"), ImagePart(raw_ref=RAW)]).message,
                ["取消"],
            )
            is None
        )
        assert (
            fast_cancel(
                with_parts(
                    incoming,
                    [TextPart(text="取消"), MentionPart(actor_id="fake-self", is_self=True)],
                ).message,
                ["取消"],
            )
            == {}
        )
    finally:
        await finish(agent)


async def test_media_only_received_message_reaches_model_without_asset_access(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        incoming = with_parts(event(agent, ""), [ImagePart(raw_ref=RAW)])
        await agent.receive(incoming)
        await agent.drain()
        assert len(model.requests) == 1
        (current,) = [m for m in model.requests[0].messages if m.role == "user"]
        assert text_parts(current.parts).endswith("：[图片]")
        assert RAW not in model.requests[0].model_dump_json()
    finally:
        await finish(agent)


async def test_outbound_check_uses_original_text_not_model_placeholders(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    original = agent.host.behavior
    parts = [
        TextPart(text="fictional reply"),
        ImagePart(raw_ref=RAW),
        MentionPart(actor_id="fictional-other", is_self=False),
        StickerPart(sticker_id="fictional-sticker", summary="虚构说明"),
    ]
    seen = []

    async def behavior(cid, phase, value, **kwargs):
        if phase == "after_generation":
            return value.model_copy(update={"parts": parts})
        return await original(cid, phase, value, **kwargs)

    async def check(text, scene, **kwargs):
        seen.append(text)
        return []

    agent.host.behavior, agent.outbound.check = behavior, check
    try:
        await agent.receive(event(agent))
        await agent.drain()
        assert seen and seen[0] == text_parts(parts)
        assert all("[图片]" not in s and "[@" not in s and "[表情" not in s for s in seen)
    finally:
        await finish(agent)


async def test_placeholder_history_obeys_existing_character_budget(tmp_path):
    agent, _, _ = await make_agent(
        tmp_path, changes={"context": {"max_chars": 3, "max_single_message_chars": 3}}
    )
    try:
        incoming = event(agent)
        save_outbound(
            agent, incoming.conversation, [ImagePart(raw_ref=RAW), FilePart(raw_ref=RAW)], "sent"
        )
        context = await agent.context.build(
            incoming.conversation, incoming.message.sender, [incoming], ""
        )
        assert [text_parts(m.parts) for m in context if m.role == "assistant"] == ["[图片"]
    finally:
        await finish(agent)


async def test_mention_names_in_history_batch_quotes_judgment_and_recheck(tmp_path):
    agent, _, model = await make_agent(
        tmp_path,
        {"text": '{"join":false,"new_topic":false,"focus":null}', "finish": "stop"},
        {"text": '{"send":true}', "finish": "stop"},
        changes={"attention": {"judge": {"messages": 1}}},
    )
    agent.instance["people"]["member"]["accounts"] = [
        {"channel": "fake", "account": "fictional-platform-account"}
    ]

    def record_speaker(name, *, scene="public_group", reason=None):
        agent.clock.advance(1)
        item = event(agent, role="member", scene=scene)
        sender = item.message.sender.model_copy(update={"display_name": name})
        item = item.model_copy(
            update={"message": item.message.model_copy(update={"sender": sender})}
        )
        agent.ledger.claim_inbound(item)
        agent.ledger.ignore(item.event_id, reason)

    try:
        record_speaker("虚构旧称")
        record_speaker("虚构新称")
        record_speaker("虚构暂停期间昵称", reason="boundary_paused")
        record_speaker("虚构私聊昵称", scene="owner_private")
        parts = [
            MentionPart(actor_id="member", is_self=False),
            MentionPart(actor_id="member", is_self=False, display_name="虚构名片"),
            MentionPart(actor_id="fictional-absent", is_self=False),
            MentionPart(actor_id="owner", is_self=True, everyone=True, display_name="虚构忽略名"),
            ImagePart(raw_ref=RAW),
        ]
        expected = (
            "[@member（昵称：虚构新称）]\n[@member（昵称：虚构名片）]\n"
            "[@fictional-absent（昵称：）]\n[@全体成员]"
        )
        agent.features = agent.features.model_copy(update={"supports_images": True})
        previous = with_parts(event(agent, scene="public_group"), parts)
        agent.ledger.claim_inbound(previous)
        agent.ledger.ignore(previous.event_id)
        agent.ledger.update_media(previous.event_id, 4, "failed")
        agent.clock.advance(1)
        current = with_parts(
            event(agent, scene="public_group", reply_to=previous.message.ref), parts
        )
        agent.ledger.claim_inbound(current)
        agent.ledger.update_media(current.event_id, 4, "failed")
        images = ImageContext(1)
        chat = await agent.context.build(
            current.conversation, current.message.sender, [current], "", images=images
        )
        images.apply(chat)
        texts = ["".join(part.text for part in msg.parts) for msg in chat]
        assert texts[-2].endswith(expected + "\n[图片 #1：没能加载]")
        assert texts[-1].endswith(
            expected + "\n[图片 #2：没能加载]\n引用：" + expected + "\n[图片 #1：没能加载]"
        )
        judge = AttentionJudgments(agent)
        assert (await judge.decide(current.conversation, [current], FACTS)).status == "ok"
        plain = with_parts(event(agent, scene="public_group"), parts)
        assert await judge.recheck(current.conversation, [plain], "虚构回复")
        for request, copies in zip(model.requests, [3, 1], strict=True):
            rendered = "\n".join(text_parts(m.parts) for m in request.messages)
            assert rendered.count(expected + "\n[图片5]") == copies
            texts.append(rendered)
        outbound = save_outbound(agent, current.conversation, parts, "sent")
        assert await agent.context.quote(outbound, current.conversation) == expected + "\n[图片]"
        for hidden in (
            "fictional-platform-account",
            "虚构暂停期间昵称",
            "虚构私聊昵称",
            "虚构忽略名",
        ):
            assert hidden not in "\n".join(texts)
        assert (
            fast_cancel(with_parts(current, [TextPart(text="取消"), parts[0]]).message, ["取消"])
            is None
        )
    finally:
        await finish(agent)


def test_everyone_mentions_render_without_looking_up_a_person():
    context = Context(SimpleNamespace(instance={}))
    part = MentionPart(actor_id="fictional-unused", is_self=False, everyone=True)
    row = {"conversation_id": "test_group", "parts": [part.model_dump()]}
    tables = {"inbound": [dict(row, message=row)], "intent": [row]}
    msg = SimpleNamespace(reply_to=None, parts=[part])
    assert context.render_parts([part], {}) == "[@全体成员]"
    assert (
        context.read_mention_names(SimpleNamespace(conversation_id="test_group"), tables, [msg])
        == {}
    )


@pytest.mark.parametrize("scene", ["owner_private", "public_group"])
async def test_numbered_images_stripped_before_reply_hooks_and_checks(tmp_path, scene, monkeypatch):
    text = (
        "  [图片 #1]  第一段[笑]  \n\n [图片 #2：没能加载]\n\n"
        "  [你发的图片 #3，可用 core_view_image 查看] [网页图片 #4]\n"
        "[网页图片 #5，可用 core_view_image 查看][动图 #6，只看到第一帧]\n"
        "  第二段[图片 #7，未附上，可用 core_view_image 查看] [图片集 #8]  "
    )
    expected = "第一段[笑]\n\n第二段 [图片集 #8]"
    agent, channel, _ = await make_agent(tmp_path, {"finish": "stop", "text": text})
    drafts, checks = [], []
    behavior, check = agent.host.behavior, agent.outbound.check

    async def observe(cid, phase, value, **kwargs):
        if phase == "after_generation":
            drafts.append(text_parts(value.parts))
        return await behavior(cid, phase, value, **kwargs)

    async def observe_check(body, *args, **kwargs):
        checks.append(body)
        return await check(body, *args, **kwargs)

    monkeypatch.setattr(agent.host, "behavior", observe)
    monkeypatch.setattr(agent.outbound, "check", observe_check)
    try:
        trace = await agent.receive(event(agent, scene=scene, mention=scene == "public_group"))
        await agent.drain()
        assert drafts == [expected] and expected in checks and text not in checks
        assert [text_parts(i.parts) for i in channel.sent] == [expected]
        [row] = [
            r for r in agent.ledger.rows("audit") if r["kind"] == "outbound.placeholder_stripped"
        ]
        assert row == {
            "kind": "outbound.placeholder_stripped",
            "at": row["at"],
            "trace_id": trace,
            "count": 7,
        }
    finally:
        await finish(agent)


async def test_rewritten_reply_strips_image_placeholders(tmp_path):
    agent, channel, model = await make_agent(
        tmp_path,
        {"finish": "stop", "text": "fictional_internal"},
        {"finish": "stop", "text": "[图片 #1]已改好[笑]"},
    )
    try:
        await agent.receive(event(agent, scene="public_group", mention=True))
        await agent.drain()
        assert len(model.requests) == 2
        assert [text_parts(i.parts) for i in channel.sent] == ["已改好[笑]"]
    finally:
        await finish(agent)
