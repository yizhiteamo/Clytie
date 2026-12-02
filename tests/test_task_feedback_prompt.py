"""B15 §7.2：只对本轮可调用的 heavy 工具提示接单回复。"""

import pytest

from clytie.agent.policy import text_parts

from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_agent_prewrite import draft, timing_agent
from .test_prompt_prefix import assert_prefix, ordinary, split_request
from .test_task_ack import declare_heavy_echo

HINT = "这里看不到任务表情。要用画图这类要等一会儿的能力时，在同一次回复里先简短说一句，例如答应下来、说要等一会儿，再调用。"


@pytest.mark.parametrize(
    "scene, supports, enabled, audience, role, expected",
    [
        ("owner_private", True, True, "all", "owner", True),
        ("public_group", True, True, "all", "member", False),
        ("public_group", False, True, "all", "owner", True),
        ("public_group", True, False, "all", "owner", True),
        ("public_group", True, True, "owner", "member", True),
        ("public_group", True, True, "owner", "owner", False),
    ],
    ids=["qq-private", "qq-group", "unsupported", "disabled", "non-owner", "owner"],
)
async def test_task_feedback_prompt_follows_reaction_visibility(
    tmp_path, scene, supports, enabled, audience, role, expected
):
    agent, channel, model = await make_agent(
        tmp_path, changes={"task_reactions": {"enabled": enabled, "audience": audience}}
    )
    declare_heavy_echo(agent)
    features = channel.features().model_copy(
        update={"supports_react": supports, "react_kinds": ["group"]}
    )
    channel.features = lambda: features
    try:
        await ordinary(agent, event(agent, scene=scene, role=role, mention=True))
        (request,) = model.requests
        prefix, state = split_request(request)
        assert "echo" in request.callable_tools
        assert HINT not in [
            part.text for msg in prefix for part in msg.parts if part.type == "text"
        ]
        assert state.splitlines().count(HINT) == int(expected)
    finally:
        await finish(agent)


@pytest.mark.parametrize("case", ["light", "forbidden", "proactive"])
async def test_task_feedback_prompt_requires_inbound_and_callable_heavy_tool(tmp_path, case):
    agent, _, model = await make_agent(
        tmp_path,
        changes={
            "permissions": {"owner": [] if case == "forbidden" else ["*"]},
            "task_reactions": {"enabled": False},
            "proactive": {"tools": {"echo": {"daily": 1}}},
        },
    )
    if case != "light":
        declare_heavy_echo(agent)
    try:
        if case == "proactive":
            await agent.submit("owner_private", topic="fictional", reason="fictional", tools=True)
            await agent.drain()
        else:
            await ordinary(agent, event(agent))
        (request,) = model.requests
        assert ("echo" in request.callable_tools) == (case != "forbidden")
        assert all(HINT not in text_parts(m.parts) for m in request.messages)
    finally:
        await finish(agent)


async def test_task_feedback_prompt_keeps_cached_prefix_and_tool_list(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    declare_heavy_echo(agent)
    try:
        await ordinary(agent, event(agent))
        agent.kernel.reactions.enabled = False
        await ordinary(agent, event(agent, "another fictional request"))
        first, second = model.requests
        assert_prefix(first, second)
        assert HINT not in split_request(first)[1]
        assert HINT in split_request(second)[1].splitlines()
        assert first.tools == second.tools and first.callable_tools == second.callable_tools
    finally:
        await finish(agent)


async def test_task_feedback_prompt_removed_when_tool_rounds_exhausted(tmp_path):
    agent, _, model = await make_agent(
        tmp_path,
        ECHO,
        changes={"agent": {"max_tool_rounds": 1}, "task_reactions": {"enabled": False}},
    )
    declare_heavy_echo(agent)
    try:
        await ordinary(agent, event(agent))
        first, second = model.requests
        assert HINT in split_request(first)[1].splitlines()
        assert not second.callable_tools
        assert all(HINT not in text_parts(m.parts) for m in second.messages)
    finally:
        await finish(agent)


async def test_prepared_first_request_includes_task_feedback_in_its_state(tmp_path):
    agent, channel, model = await timing_agent(tmp_path)
    declare_heavy_echo(agent)
    agent.kernel.reactions.enabled = False
    incoming = event(agent, role="member", scene="public_group", mention=True)
    try:
        await agent.receive(incoming)
        await draft(agent, incoming).task
        (request,) = model.requests
        assert HINT in split_request(request)[1].splitlines()
        assert not channel.sent and not agent.ledger.rows("record")
    finally:
        await agent.clock.advance_and_drain(3)
        await finish(agent)
