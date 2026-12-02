"""从预写、主动开口、轻量判断和出站改写的请求核对 B14 提示边界。"""

import json

import pytest

from clytie.abilities import HEADING
from clytie.agent.policy import text_parts

from .host_helpers import enable
from .test_agent import event, finish, make_agent
from .test_agent_judgment import ANSWER, FACTS, group
from .test_agent_prewrite import draft, prompt


@pytest.mark.parametrize("role", ["owner", "member"])
async def test_group_prewrite_respects_private_tool_visibility(tmp_path, role):
    agent, channel, model = await make_agent(tmp_path, changes={"permissions": {"owner": ["*"]}})
    try:
        await enable(agent.host, "chat-timing")
        item = event(agent, role=role, scene="public_group", mention=True)
        await agent.receive(item)
        await draft(agent, item).task
        (prepared,) = model.requests
        assert not channel.sent
        assert ("echo" in {t.name for t in prepared.tools}) == (role == "owner")
        assert ("echo" in prepared.callable_tools) == (role == "owner")
        assert ("echo:" in prompt(prepared)) == (role == "owner")
        fixed = text_parts(prepared.messages[0].parts)
        assert HEADING in fixed and "echo-tool" not in fixed
        await agent.clock.advance_and_drain(3)
        await agent.drain()
        assert len(model.requests) == len(channel.sent) == 1
    finally:
        await finish(agent)


async def test_proactive_keeps_private_tool_definitions_and_owner_dm_overview(tmp_path):
    agent, _, model = await make_agent(
        tmp_path,
        changes={"permissions": {"owner": ["*"]}, "proactive": {"tools": {"echo": {"daily": 2}}}},
    )
    try:
        await agent.submit("owner_private", topic="fictional topic", reason="test", tools=True)
        await agent.drain()
        await agent.submit("test_group", topic="fictional topic", reason="test")
        await agent.drain()
        private, public = model.requests
        assert private.tools == public.tools and "echo" in {t.name for t in public.tools}
        assert "echo" in private.callable_tools and not public.callable_tools
        owner_prefix = text_parts(private.messages[0].parts)
        assert (
            HEADING in owner_prefix
            and "echo-tool" in owner_prefix
            and "别人面前不提" in owner_prefix
        )
        group_prefix = text_parts(public.messages[0].parts)
        assert HEADING in group_prefix and "echo-tool" not in group_prefix
    finally:
        await finish(agent)


async def test_judgment_and_outbound_rewrite_omit_ability_overview(tmp_path):
    agent, _, model = await make_agent(
        tmp_path,
        {"text": json.dumps(ANSWER), "finish": "stop"},
        {"text": "fictional_internal", "finish": "stop"},
        {"text": "fictional safe reply", "finish": "stop"},
    )
    try:
        item = group(agent, "fictional group question", mention=True)
        assert (await agent.judgments.decide(item.conversation, [item], FACTS)).join
        await agent.receive(item)
        await agent.drain()
        judgment, reply, rewrite = model.requests
        assert HEADING in text_parts(reply.messages[0].parts)
        for auxiliary in (judgment, rewrite):
            assert HEADING not in prompt(auxiliary)
            assert "- 记事：" not in prompt(auxiliary)
    finally:
        await finish(agent)
