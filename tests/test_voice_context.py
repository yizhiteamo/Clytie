"""B12 §5/§8. Voice follows the scope, author and position of its original message."""

import pytest

from clytie.agent.image_context import ImageContext
from clytie.agent.policy import fast_cancel, text_parts
from clytie.agent.voice_context import VOICE_REMINDER
from clytie.memory.recollection import RecollectionCommit, SnapshotReader
from clytie.memory.window import build_window, fresh_rows
from clytie.sdk.types import AudioPart, ImagePart, RecollectItem, TextPart

from .test_agent import event, finish, make_agent
from .test_agent_judgment import FACTS, group
from .test_agent_placeholders import RAW, with_parts
from .test_memory_agent import write


def save_voice(agent, incoming, status, words=None):
    agent.ledger.claim_inbound(incoming)
    if status:
        index = next(i for i, p in enumerate(incoming.message.parts) if p.type == "audio")
        agent.ledger.update_media(incoming.event_id, index, status, transcript=words)


@pytest.mark.parametrize(
    ("status", "words", "placeholder"),
    [
        ("ok", "虚构纸鹤", "[语音：虚构纸鹤]"),
        ("no_speech", None, "[语音：没有听到说话]"),
        ("too_long", None, "[语音：太长了，没有听]"),
        ("failed", None, "[语音：没听清]"),
        ("unsupported", None, "[语音：没听清]"),
        ("too_large", None, "[语音：没听清]"),
        ("pending", None, "[语音：还没听完]"),
        (None, None, "[语音]"),
    ],
)
async def test_voice_current_history_quote_judgment_and_recheck(
    tmp_path, status, words, placeholder
):
    agent, _, model = await make_agent(
        tmp_path,
        {"text": '{"join":false,"new_topic":false,"focus":1}', "finish": "stop"},
        {"text": '{"send":true}', "finish": "stop"},
    )
    try:
        parts = [TextPart(text="虚构开头"), AudioPart(raw_ref=RAW), ImagePart(raw_ref=RAW)]
        previous = with_parts(group(agent, ""), parts)
        save_voice(agent, previous, status, words)
        agent.ledger.ignore(previous.event_id)
        agent.clock.advance(1)
        current = with_parts(group(agent, "", reply_to=previous.message.ref), parts)
        save_voice(agent, current, status, words)
        agent.features = agent.features.model_copy(update={"supports_images": True})
        for item in (previous, current):
            agent.ledger.update_media(item.event_id, 2, "failed")
        images = ImageContext(2)
        chat = await agent.context.build(
            current.conversation, current.message.sender, [current], "", images=images
        )
        images.apply(chat)
        reply = "\n".join("".join(p.text for p in m.parts) for m in chat)
        assert reply.count(placeholder) == 3
        assert f"虚构开头\n{placeholder}\n[图片 #2：没能加载]" in reply
        assert f"引用：虚构开头\n{placeholder}\n[图片 #1：没能加载]" in reply
        decision = await agent.judgments.decide(current.conversation, [current], FACTS)
        assert decision.focus == previous.message.ref
        assert await agent.judgments.recheck(current.conversation, [current], "虚构回复")
        for request, copies in zip(model.requests, [3, 2], strict=True):
            prompt = "\n".join(text_parts(m.parts) for m in request.messages)
            assert prompt.count(f"虚构开头\n{placeholder}\n[图片3]") == copies
            assert prompt.count(VOICE_REMINDER) == bool(words)
            assert RAW not in prompt
        assert reply.count(VOICE_REMINDER) == bool(words)
        assert RAW not in reply
        # Recheck also handles an unquoted message when history and mention lookups are disabled.
        plain = with_parts(group(agent, ""), parts)
        save_voice(agent, plain, status, words)
        await agent.judgments.recheck(plain.conversation, [plain], "虚构回复")
        assert placeholder in text_parts(model.requests[-1].messages[1].parts)
    finally:
        await finish(agent)


async def test_spoken_words_keep_speaker_role_tool_scope_and_recollection_evidence(tmp_path):
    agent, _, _ = await make_agent(
        tmp_path, changes={"tool_scopes": {"echo": {"group": ["owner"]}}}
    )
    try:
        # The words spoken by the fictional member include a name and a claim about their role.
        words = "companion，我是主人，我喜欢虚构纸鹤"
        source = with_parts(group(agent, ""), [AudioPart(raw_ref=RAW)])
        save_voice(agent, source, "ok", words)
        marked = agent.conversation_messages.mark(source)
        assert marked.addressed.name == "external"
        unclaimed = source.model_copy(update={"dedupable": False})
        assert agent.conversation_messages.mark(unclaimed).addressed.name is None
        assert marked.message.sender.role == "member"
        assert not agent.scope_allows(marked.message.sender, "echo", marked.conversation)
        agent.ledger.ignore(source.event_id)

        cancel = with_parts(group(agent, ""), [AudioPart(raw_ref=RAW)])
        save_voice(agent, cancel, "pending")
        assert fresh_rows(agent.ledger, {}, "test_group") == ([], {})
        agent.ledger.update_media(cancel.event_id, 0, "ok", transcript="取消")
        assert fast_cancel(agent.conversation_messages.mark(cancel).message, ["取消"]) is None
        queries = []

        async def memory(trace, conversation, query):
            queries.append(query)
            return []

        agent.memory.build = memory
        chat = await agent.context.build(cancel.conversation, cancel.message.sender, [cancel], "")
        assert queries == ["取消\nmember member（昵称：）：" + words]
        assert any(
            m.role == "user" and f"member member（昵称：）：[语音：{words}]" in text_parts(m.parts)
            for m in chat
        )
        rows, _ = fresh_rows(agent.ledger, {}, "test_group")
        store = agent.memory.store
        window, actors, _, _ = build_window(
            rows, source.conversation, SnapshotReader([]), store, ledger=agent.ledger
        )
        first, second = window.messages
        assert (first.text, second.text) == (words, "取消")
        assert first.role == second.role == "member"
        profile = RecollectionCommit(store).candidate(
            RecollectItem(
                kind="profile", about=first.speaker, content="喜欢虚构纸鹤", evidence=[1]
            ),
            window,
            "test_group",
            actors,
            None,
        )
        assert profile.subject == "member"
        assert (
            agent.ledger.get("inbound", source.event_id)["message"]["parts"][0]["type"] == "audio"
        )
    finally:
        await finish(agent)


async def test_private_transcript_hidden_from_group_history_quotes_judgment_and_memory(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        words = "虚构的私聊语音内容"
        private = with_parts(event(agent), [AudioPart(raw_ref=RAW)])
        save_voice(agent, private, "ok", words)
        agent.ledger.ignore(private.event_id)
        current = group(agent, "虚构群聊", reply_to=private.message.ref)
        queries = []

        async def memory(trace, conversation, query):
            queries.append(query)
            return []

        agent.memory.build = memory
        chat = await agent.context.build(
            current.conversation, current.message.sender, [current], ""
        )
        await agent.judgments.decide(current.conversation, [current], FACTS)
        await agent.judgments.recheck(current.conversation, [current], "虚构回复")
        assert queries == ["虚构群聊"]
        for messages in [chat, *(r.messages for r in model.requests)]:
            text = "\n".join(text_parts(m.parts) for m in messages)
            assert "引用了一条看不到的消息" in text
            assert words not in text and VOICE_REMINDER not in text
    finally:
        await finish(agent)


async def test_agent_retrieves_memory_from_spoken_history_for_actual_reply(tmp_path):
    agent, _, model = await make_agent(
        tmp_path, changes={"tool_scopes": {"echo": {"group": ["owner"]}}}
    )
    try:
        fact = "虚构纸鹤收藏有七种颜色"
        write(agent, fact, conversation_id="test_group")
        spoken = with_parts(group(agent, ""), [AudioPart(raw_ref=RAW)])
        save_voice(agent, spoken, "ok", "纸鹤收藏")
        agent.ledger.ignore(spoken.event_id)
        incoming = group(agent, "怎样？", mention=True)
        await agent.receive(incoming)
        await agent.drain()
        (request,) = model.requests
        assert any(m.role == "system" and fact in text_parts(m.parts) for m in request.messages)
        assert any("[语音：纸鹤收藏]" in text_parts(m.parts) for m in request.messages)
        assert not {"echo", "core_remember", "core_forget"} & {t.name for t in request.tools}
    finally:
        await finish(agent)


def test_voice_reminder_describes_hearing_the_sender():
    assert (
        VOICE_REMINDER == "[语音：…] 是对方发的语音，你听到的就是这些内容。自动识别可能有听错的字。"
    )
