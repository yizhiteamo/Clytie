"""B4b uses fictional actors, configuration and tools only."""

from types import SimpleNamespace

import pytest

from clytie.agent.service import Agent
from clytie.config import load_home

from .test_config import make_home, write_yaml


@pytest.mark.parametrize(
    "kind,role,actor,scope,allowed",
    [
        ("private", "owner", "owner", {"private": ["owner"]}, True),
        ("private", "member", "member", {"private": ["owner"]}, False),
        *[
            ("group", role, role, {"group": ["owner", "peer", "member", "stranger"]}, True)
            for role in ("owner", "peer", "member", "stranger")
        ],
        ("group", "member", "excluded", {"exclude": ["excluded"]}, False),
        ("group", "owner", "owner", {"exclude": ["owner"]}, True),
        ("group", "member", "member", {"group": []}, False),
        ("group", "member", "member", {"private": []}, True),
        ("future", "owner", "owner", {}, False),
        ("future", "member", "member", None, True),
    ],
)
def test_tool_scope_table(kind, role, actor, scope, allowed):
    agent = SimpleNamespace(config={"tool_scopes": {} if scope is None else {"draw_image": scope}})
    assert (
        Agent.scope_allows(
            agent,
            SimpleNamespace(role=role, actor_id=actor),
            "draw_image",
            SimpleNamespace(kind=kind),
        )
        == allowed
    )


@pytest.mark.parametrize(
    "scope",
    [
        [],
        {"draw_image": []},
        {"draw_image": {"unexpected": []}},
        {"draw_image": {"private": ["admin"]}},
        {"draw_image": {"exclude": ["missing"]}},
        {"draw_image": {"exclude": ["owner"]}},
    ],
)
def test_invalid_tool_scope_configuration(tmp_path, scope):
    home, root, instance, companion = make_home(tmp_path)
    companion["tool_scopes"] = scope
    companion["web_image_sharing"] = {"scope": scope.get("draw_image") if scope else scope}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=root)
    assert not report.valid
    assert any("tool_scopes" in error.pointer for error in report.errors)
    assert any("web_image_sharing" in error.pointer for error in report.errors)


async def test_excluded_tool_is_denied_even_if_model_calls_its_visible_definition(
    tmp_path, monkeypatch
):
    from clytie.sdk import CancelToken
    from clytie.sdk.types import ToolCall

    from .test_agent import event, finish, make_agent
    from .test_agent_acceptance import ECHO

    agent, _, model = await make_agent(
        tmp_path, ECHO, {"finish": "stop", "text": "fictional reply"}
    )
    agent.config["tool_scopes"] = {"echo": {"exclude": ["excluded"]}}
    attempts = []

    async def prepare(*args):
        attempts.append(args)
        raise AssertionError("excluded plugin reached prepare")

    capability = agent.host.registrations(agent.cid, "tool")[0].implementation
    monkeypatch.setattr(capability, "prepare", prepare)
    try:
        incoming = event(agent, role="member", actor="excluded", scene="public_group", mention=True)
        specs, status = await agent.tools(incoming.conversation, incoming.message.sender)
        assert "echo" not in [spec.name for spec in specs]
        assert "echo: permission" in status
        trace = await agent.receive(incoming)
        await agent.drain()
        assert "echo" in [spec.name for spec in model.requests[0].tools]
        assert "echo" not in model.requests[0].callable_tools
        assert attempts == []
        assert not agent.ledger.rows("invocation")
        result = await agent._execute_tool(
            trace,
            incoming.conversation,
            incoming.message.sender,
            ToolCall(call_id="fictional_call", tool="echo", arguments={}),
            specs,
            CancelToken(),
        )
        assert result.status == "denied" and result.error.code == "permission"
        assert trace not in agent.kernel.reactions.heavy_results
    finally:
        await finish(agent)


async def test_scene_tool_definitions_stay_sorted_across_actors_and_proactive_reply(tmp_path):
    from .test_agent import event, finish, make_agent

    agent, _, model = await make_agent(
        tmp_path, changes={"tool_scopes": {"echo": {"group": ["owner"]}}}
    )
    try:
        for role in ("owner", "member"):
            await agent.receive(event(agent, role=role, scene="public_group", mention=True))
            await agent.drain()
        await agent.submit("test_group", topic="fictional topic", reason="test")
        await agent.drain()
        owner, member, proactive = model.requests
        assert owner.tools == member.tools == proactive.tools
        names = [s.name for s in owner.tools]
        assert names == sorted(set(names))
        assert {
            "echo",
            "core_remember",
            "core_report_boundary",
            "core_cancel_task",
            "core_view_image",
            "core_view_appearance",
            "core_recall_material",
        } <= set(names)
        assert "core_cancel_task" not in owner.callable_tools
        assert owner.callable_tools == ("echo", "core_recall", "core_remember", "core_forget")
        assert member.callable_tools == ("core_recall", "core_report_boundary")
        assert proactive.callable_tools == ()
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    ("name", "status", "code"),
    [("core_remember", "denied", "permission"), ("fictional_unknown", "error", "unknown_tool")],
)
async def test_core_tool_outside_callable_list_and_unknown_tool(tmp_path, name, status, code):
    from clytie.sdk import CancelToken
    from clytie.sdk.types import ToolCall

    from .test_agent import event, finish, make_agent

    agent, _, _ = await make_agent(tmp_path)
    try:
        incoming = event(agent, role="member", scene="public_group", mention=True)
        actor, conversation = incoming.message.sender, incoming.conversation
        specs, _ = await agent.tools(conversation, actor)
        call = ToolCall(call_id="fictional_call", tool=name, arguments={})
        result = await agent.execute(
            "fictional_trace", conversation, actor, call, specs, CancelToken()
        )
        assert (result.status, result.error.code) == (status, code)
        assert not agent.memory.store.all_records()
    finally:
        await finish(agent)


async def test_legacy_model_receives_only_callable_definitions_in_original_order(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    from .test_agent import event, finish, make_agent

    agent, _, model = await make_agent(
        tmp_path, changes={"tool_scopes": {"echo": {"group": ["owner"]}}}
    )
    try:
        manifest = agent.host.manifests["fake-model"]
        data = {**manifest.data, "requires": {"sdk": ">=0.26,<1.0"}}
        monkeypatch.setitem(agent.host.manifests, "fake-model", replace(manifest, data=data))
        for role in ("owner", "member"):
            await agent.receive(event(agent, role=role, scene="public_group", mention=True))
            await agent.drain()
        owner, member = model.requests
        assert owner.callable_tools is None and member.callable_tools is None
        assert [s.name for s in owner.tools] == [
            "echo",
            "core_recall",
            "core_remember",
            "core_forget",
        ]
        assert [s.name for s in member.tools] == ["core_recall", "core_report_boundary"]
    finally:
        await finish(agent)


def test_unknown_tool_is_notice_and_owner_present_config_is_valid(tmp_path):
    home, root, _, companion = make_home(tmp_path)
    companion["tool_scopes"] = {"inactive_tool": {"private": ["owner"]}}
    companion.setdefault("boundary", {})["admission"] = "owner_present"
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=root)
    assert report.valid, report.errors
    codes = {item["code"] for item in report.dialogue_notices}
    assert "tool_scope_unavailable" in codes
    assert "owner_present_requires_membership" in codes
