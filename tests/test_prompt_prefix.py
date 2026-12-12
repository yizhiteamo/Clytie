"""B13 的连续请求验收。使用模拟时钟、脚本模型和虚构平台。"""

import re
from uuid import uuid4

import pytest

from clytie.agent.materials import RETAINED_NOTICE
from clytie.agent.policy import text_parts
from clytie.sdk import CancelToken, Transcript
from clytie.sdk.behavior import Defer, Mode, Respond, Skip
from clytie.sdk.types import (
    AudioPart,
    ChatMessage,
    ContextSection,
    ImagePart,
    MediaContent,
    TextPart,
)

from .test_agent import event, finish, make_agent
from .test_agent_judgment import group
from .test_agent_placeholders import with_parts
from .test_vision_image import encoded_image
from .test_voice_intake import make_voice, pcm, setup_audio


def split_request(request):
    messages = list(request.messages)
    assert messages[0].role == "system"
    tail_at = next(i for i, m in enumerate(messages[1:], 1) if m.role == "system")
    assert tail_at > 1
    assert all(
        m.role == "system" or (m.role == "user" and text_parts(m.parts).startswith(RETAINED_NOTICE))
        for m in messages[tail_at:]
    )
    return messages[:tail_at], "\n".join(text_parts(m.parts) for m in messages[tail_at:])


def user_bodies(prefix):
    return [text_parts(m.parts) for m in prefix if m.role == "user"]


def label(body):
    match = re.match(r"^\[#(\d+)\]", body)
    assert match, body
    return int(match[1])


def target_numbers(tail):
    (target,) = [line for line in tail.splitlines() if "本次要回应" in line]
    return [int(n) for n in re.findall(r"\[#(\d+)\]", target)]


def prefix_content(messages):
    # The conversation breakpoint moves to the newest eligible message each round.
    return [m.model_dump(exclude={"cache_breakpoint"}) for m in messages]


def assert_prefix(first, second):
    prefix, _ = split_request(first)
    assert prefix_content(second.messages[: len(prefix)]) == prefix_content(prefix)


async def ordinary(agent, incoming):
    await agent.receive(incoming)
    await agent.drain()
    agent.clock.advance(1)


async def test_dialogue_breakpoint_precedes_retained_user_material(tmp_path):
    from .test_agent_materials import ARTICLE, stored, tool_round

    agent, _, model = await make_agent(tmp_path, tool_round("echo", {"text": "fictional"}))
    try:
        await stored(agent, ARTICLE)
        for text in ("fictional first question", "fictional second question"):
            await ordinary(agent, event(agent, text))
        first, second = model.requests[-2:]
        prefix, state = split_request(first)
        assert ARTICLE["title"] in state
        assert any(
            m.role == "user" and ARTICLE["title"] in text_parts(m.parts)
            for m in first.messages[len(prefix) :]
        )
        assert prefix[-1].role == "user" and "fictional first question" in text_parts(
            prefix[-1].parts
        )
        assert prefix[-1].cache_breakpoint
        assert_prefix(first, second)
        assert [i for i, m in enumerate(first.messages) if m.cache_breakpoint] == [
            0,
            len(prefix) - 1,
            len(first.messages) - 1,
        ]
    finally:
        await finish(agent)


async def test_main_reply_orders_active_state_and_target_after_chat(tmp_path, monkeypatch):
    agent, _, model = await make_agent(tmp_path)
    previous = agent.host.behavior

    async def behavior(cid, phase, inputs, **kwargs):
        if phase == "before_attention":
            return Mode(name="fictional mode", params={})
        return await previous(cid, phase, inputs, **kwargs)

    async def sections(*args, **kwargs):
        return [ContextSection(title="fictional plugin", text="fictional section", priority=1)]

    async def memory(*args):
        return [ChatMessage(role="system", parts=[TextPart(text="fictional memory")])]

    monkeypatch.setattr(agent.host, "behavior", behavior)
    monkeypatch.setattr(agent.host, "context_sections", sections)
    monkeypatch.setattr(agent, "memory_context", memory)
    try:
        incoming = group(agent, "fictional target", mention=True)
        await agent.boundary.report(uuid4().hex, incoming.message.sender, "romance", CancelToken())
        await ordinary(agent, incoming)
        (request,) = model.requests
        prefix, tail = split_request(request)
        assert "fictional target" in user_bodies(prefix)[-1]
        markers = [
            "能力状态：",
            "最近任务",
            "fictional memory",
            "当前模式：fictional mode",
            "fictional plugin",
            "fictional section",
            "近期试过越界请求的人",
            "本次要回应",
        ]
        assert all(marker not in str(prefix) for marker in markers)
        offsets = [tail.index(marker) for marker in markers]
        assert offsets == sorted(offsets)
        assert [i for i, m in enumerate(request.messages) if m.cache_breakpoint] == [
            0,
            len(prefix) - 1,
            len(request.messages) - 1,
        ]
    finally:
        await finish(agent)


async def test_proactive_history_precedes_trigger_and_state(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        await ordinary(agent, event(agent, "fictional earlier turn"))
        await agent.submit("owner_private", topic="fictional proactive topic", reason="test")
        await agent.drain()
        reply, proactive = model.requests
        assert_prefix(reply, proactive)
        prefix, state = split_request(proactive)
        assert prefix[-1].role == "assistant"
        assert "fictional proactive topic" not in str(prefix)
        assert "fictional proactive topic" in state and "主动开口" in state
        assert [i for i, m in enumerate(proactive.messages) if m.cache_breakpoint] == [
            0,
            len(prefix) - 2,
            len(proactive.messages) - 1,
        ]
    finally:
        await finish(agent)


@pytest.mark.parametrize("scene", ["owner_private", "public_group"])
@pytest.mark.parametrize("source_in_window", [True, False])
async def test_images_quotes_and_voice_survive_into_next_full_prefix(
    tmp_path, monkeypatch, scene, source_in_window
):
    agent, channel, model = await make_voice(tmp_path)
    if not source_in_window:
        agent.config["context"] = {"max_messages": 3, "history_step": 3}
    agent.features = agent.features.model_copy(update={"supports_images": True})
    features = channel.features().model_copy(update={"supports_media_fetch": True})
    monkeypatch.setattr(channel, "features", lambda: features)

    async def fetch(part, cancel, **kwargs):
        if part.type == "image":
            return MediaContent(
                data=encoded_image("PNG", color=part.raw_ref), media_type="image/png"
            )
        return MediaContent(data=pcm(1), media_type="audio/wav")

    async def transcribe(*args):
        return Transcript(text="fictional spoken words")

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    try:
        source = event(agent, "fictional original", scene=scene, mention=True)
        source = with_parts(source, [*source.message.parts, ImagePart(raw_ref="red")])
        await ordinary(agent, source)
        if not source_in_window:
            for i in range(2):
                filler = event(agent, f"fictional filler {i}", scene=scene)
                agent.ledger.claim_inbound(filler)
                agent.ledger.ignore(filler.event_id)
                agent.clock.advance(1)
        reply = event(
            agent, "fictional quotation", scene=scene, mention=True, reply_to=source.message.ref
        )
        reply = with_parts(
            reply, [*reply.message.parts, ImagePart(raw_ref="blue"), AudioPart(raw_ref="voice")]
        )
        await ordinary(agent, reply)
        await ordinary(agent, event(agent, "fictional next", scene=scene, mention=True))
        original, quoted, follow_up = model.requests
        assert_prefix(quoted, follow_up)
        prefix, _ = split_request(quoted)
        earlier, quoted_text = user_bodies(prefix)
        if source_in_window:
            assert_prefix(original, quoted)
            assert "fictional original" in earlier and "[图片 #1]" in earlier
            current_number, quoted_number = 2, 1
        else:
            assert "fictional filler 1" in earlier
            current_number, quoted_number = 1, 2
        body, quote = quoted_text.split("引用：")
        assert "fictional quotation" in body and f"[图片 #{current_number}]" in body
        assert "fictional original" in quote and f"[图片 #{quoted_number}]" in quote
        assert "[语音：fictional spoken words]" in quoted_text
        images = [
            part.asset.asset_id for msg in prefix for part in msg.parts if part.type == "image"
        ]
        assert len(images) == len(set(images)) == 2
        if scene == "public_group":
            assert [label(earlier), label(quoted_text)] == [1, 2]
    finally:
        await finish(agent)


def delay_attention(agent, monkeypatch, deadlines, *, skip=()):
    previous = agent.host.behavior

    async def behavior(cid, phase, inputs, **kwargs):
        if phase == "attention":
            actor = inputs[0].message.sender.actor_id
            if actor in skip:
                return Skip()
            remaining = deadlines.get(actor, 0) - agent.clock.monotonic()
            return Defer(seconds=remaining) if remaining > 0 else Respond()
        return await previous(cid, phase, inputs, **kwargs)

    monkeypatch.setattr(agent.host, "behavior", behavior)


async def test_group_target_precedes_already_visible_later_speaker(tmp_path, monkeypatch):
    agent, _, model = await make_agent(tmp_path)
    delay_attention(agent, monkeypatch, {"speaker_a": 3}, skip={"speaker_b"})
    try:
        await agent.receive(group(agent, "fictional amber", actor="speaker_a", mention=True))
        await agent.clock.advance_and_drain(1)
        b = group(agent, "fictional blue", actor="speaker_b")
        await agent.receive(b)
        assert agent.ledger.get("inbound", b.event_id)["state"] == "ignored"
        await agent.clock.advance_and_drain(2)
        await agent.drain()
        await ordinary(agent, group(agent, "fictional green", actor="speaker_a", mention=True))
        first, second = model.requests
        prefix, tail = split_request(first)
        a_body, b_body = user_bodies(prefix)
        assert "fictional amber" in a_body and "fictional blue" in b_body
        assert target_numbers(tail) == [label(a_body)]
        assert_prefix(first, second)
    finally:
        await finish(agent)


async def test_group_invisible_interleaving_changes_prefix_only_from_newly_visible_row(
    tmp_path, monkeypatch
):
    agent, _, model = await make_agent(tmp_path)
    delay_attention(agent, monkeypatch, {"speaker_a": 4, "speaker_b": 6})
    try:
        await agent.receive(group(agent, "fictional amber one", actor="speaker_a", mention=True))
        await agent.clock.advance_and_drain(1)
        b = group(agent, "fictional blue", actor="speaker_b", mention=True)
        await agent.receive(b)
        await agent.clock.advance_and_drain(1)
        await agent.receive(group(agent, "fictional amber two", actor="speaker_a", mention=True))
        await agent.clock.advance_and_drain(2)
        await agent.drain()
        assert agent.ledger.get("inbound", b.event_id)["state"] == "received"
        (first,) = model.requests
        first_prefix, first_tail = split_request(first)
        a1, a2 = user_bodies(first_prefix)
        assert "fictional amber one" in a1 and "fictional amber two" in a2
        assert target_numbers(first_tail) == [label(a1), label(a2)]
        await agent.clock.advance_and_drain(2)
        await agent.drain()
        await ordinary(agent, group(agent, "fictional green", actor="speaker_a", mention=True))
        _, second, third = model.requests
        second_prefix, second_tail = split_request(second)
        a1_again, b_body, a2_again = user_bodies(second_prefix)
        assert "fictional blue" in b_body and "fictional amber two" in a2_again
        assert second_prefix[:2] == first_prefix[:2] and a1_again == a1
        assert target_numbers(second_tail) == [label(b_body)]
        assert_prefix(second, third)
    finally:
        await agent.clock.advance_and_drain(6)
        await finish(agent)


async def test_long_group_batch_keeps_all_overflow_in_one_user_message(tmp_path, monkeypatch):
    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_single_message_chars": 100}}
    )
    delay_attention(agent, monkeypatch, {"member": 3})
    try:
        payloads = ["a" * 140 + "fictional red end", "b" * 151 + "fictional blue end"]
        for body in payloads:
            await agent.receive(group(agent, body))
            await agent.clock.advance_and_drain(1)
        await agent.clock.advance_and_drain(1)
        await agent.drain()
        await ordinary(agent, group(agent, "fictional green", mention=True))
        first, second = model.requests
        prefix, tail = split_request(first)
        h1, h2, overflow = user_bodies(prefix)
        expected_pieces = []
        for content, head in zip(payloads, (h1, h2), strict=True):
            cut = head.index(content[0] * 8)
            kept = head[cut:]
            assert len(head) == 100 and content.startswith(kept)
            number = label(head)
            expected_pieces.append(f"[#{number}]续文：\n" + content[len(kept) :])
        assert overflow == "\n".join(expected_pieces)
        assert target_numbers(tail) == [label(h1), label(h2)]
        assert [i for i, m in enumerate(first.messages) if m.cache_breakpoint] == [
            0,
            len(prefix) - 2,
            len(first.messages) - 1,
        ]
        assert [i for i, m in enumerate(second.messages) if m.cache_breakpoint] == [
            0,
            len(split_request(second)[0]) - 1,
            len(second.messages) - 1,
        ]
        assert [m.model_dump(exclude={"cache_breakpoint"}) for m in second.messages[:3]] == [
            m.model_dump(exclude={"cache_breakpoint"}) for m in prefix[:3]
        ]
        assert all(
            "fictional red end" not in s and "fictional blue end" not in s
            for s in user_bodies(split_request(second)[0])
        )
    finally:
        await agent.clock.advance_and_drain(3)
        await finish(agent)
