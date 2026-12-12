"""B7f 的本轮时间和群聊说明；检查实际交给假模型的消息。"""

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from clytie.agent.policy import text_parts
from clytie.sdk.types import ModelTurn

from .test_agent import event, finish, make_agent
from .test_agent_judgment import ANSWER, FACTS, group
from .test_agent_materials import tool_round
from .test_agent_prewrite import draft, timing_agent
from .test_prompt_prefix import delay_attention

NOW = "现在是 2000-01-02 周日 03:46。"
LOOK_UP = "你知道的作品、产品和新闻可能不是最新的。对方说到最近的事而你不确定时，能查就先查；查不了就按对方说的理解，不凭印象反问或纠正。"
OTHER_PERSON = (
    "有人在叫或问另一个人时（叫了别人的名字、@ 了别人、回复别人），那是在和那个人说话，一般不接。"
)
NATURAL_REPLY = "直接说你想说的，不要点破别人在叫谁、不替别人应声。"


def configure_time(agent):
    agent.clock.local_tz = ZoneInfo("Asia/Tokyo")
    agent.clock.set(datetime(2000, 1, 1, 18, 46, 37, tzinfo=timezone.utc))


def assert_turn_state(request, expected):
    state = next(m for m in request.messages[1:] if m.role == "system")
    assert text_parts(state.parts).splitlines()[0] == expected
    assert sum(text_parts(m.parts).count("现在是 ") for m in request.messages) == 1


async def test_reply_and_proactive_start_state_with_local_time_and_keep_search_rule(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        configure_time(agent)
        await agent.receive(event(agent))
        await agent.drain()
        agent.clock.advance(60)
        await agent.submit("owner_private", topic="fictional topic", reason="test")
        await agent.drain()
        reply, proactive = model.requests
        assert_turn_state(reply, NOW)
        assert_turn_state(proactive, "现在是 2000-01-02 周日 03:47。")
        assert LOOK_UP in text_parts(reply.messages[0].parts)
        assert reply.messages[0] == proactive.messages[0]
    finally:
        await finish(agent)


async def test_prepared_reply_has_time_before_quiet_period_ends(tmp_path):
    agent, _, model = await timing_agent(tmp_path)
    try:
        configure_time(agent)
        incoming = group(agent, "fictional question", mention=True)
        await agent.receive(incoming)
        await draft(agent, incoming).task
        (request,) = model.requests
        assert not agent.ledger.rows("record")
        await agent.clock.advance_and_drain(3)
        await agent.drain()
        assert_turn_state(request, NOW)
        assert len(model.requests) == 1
    finally:
        await finish(agent)


async def test_task_result_round_reuses_time_after_clock_advances(tmp_path):
    async def task(req, token):
        agent.clock.advance(61)
        return ModelTurn(**tool_round("echo", {"text": "fictional output"}), usage={})

    agent, channel, model = await make_agent(tmp_path, task)
    try:
        configure_time(agent)
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert agent.ledger.get("record", trace)["kind"] == "task" and channel.sent
        first, result = model.requests
        assert_turn_state(first, NOW)
        assert_turn_state(result, NOW)
        assert result.messages[: len(first.messages)] == first.messages
        assert result.messages[-1].role == "tool"
    finally:
        await finish(agent)


@pytest.mark.parametrize("path", ["natural", "name", "partner", "others", "recheck"])
async def test_attention_and_recheck_receive_local_time_and_targeted_guidance(tmp_path, path):
    answer = {"send": True} if path == "recheck" else dict(ANSWER, calling_me=path == "name")
    agent, _, model = await make_agent(tmp_path, {"text": json.dumps(answer), "finish": "stop"})
    try:
        configure_time(agent)
        incoming = group(agent, "fictional question")
        if path == "recheck":
            await agent.judgments.recheck(incoming.conversation, [incoming], "fictional draft")
        else:
            facts = FACTS.model_copy(
                update={
                    "name_hit": path == "name",
                    "follow_up": path if path in {"partner", "others"} else "none",
                }
            )
            await agent.judgments.decide(incoming.conversation, [incoming], facts)
        (request,) = model.requests
        assert any(
            NOW in text_parts(m.parts).splitlines() for m in request.messages if m.role == "system"
        )
        assert (OTHER_PERSON in text_parts(request.messages[0].parts)) == (
            path in {"natural", "partner", "others"}
        )
    finally:
        await finish(agent)


@pytest.mark.parametrize("addressing", ["natural", "mention", "name", "private"])
async def test_only_natural_group_reply_receives_speaking_guidance(
    tmp_path, monkeypatch, addressing
):
    agent, _, model = await make_agent(tmp_path)
    delay_attention(agent, monkeypatch, {})
    try:
        incoming = (
            event(agent)
            if addressing == "private"
            else group(
                agent,
                "companion" if addressing == "name" else "fictional question",
                mention=addressing == "mention",
            )
        )
        await agent.receive(incoming)
        await agent.drain()
        (request,) = model.requests
        assert (
            NATURAL_REPLY
            in "\n".join(text_parts(m.parts) for m in request.messages[1:] if m.role == "system")
        ) == (addressing == "natural")
        assert (
            "看完觉得这次不用说话，就什么都不写，不要写任何表示不回复的标记。"
            in str(request.messages)
        ) == (addressing == "natural")
        assert NATURAL_REPLY not in text_parts(request.messages[0].parts)
    finally:
        await finish(agent)
