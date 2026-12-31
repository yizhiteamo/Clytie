"""B14 end-to-end checks with handwritten actors, a scripted model and a fake channel."""

import json
from types import SimpleNamespace

import pytest

from clytie import cli
from clytie.agent.persona import RELATIONSHIP, RULES
from clytie.agent.policy import text_parts
from clytie.api import local_status
from clytie.api.operations import companion_operation

from .host_helpers import plugin
from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_config import ROOT, make_home, write_yaml


@pytest.mark.parametrize("role", ["owner", "member", "stranger", "peer"])
async def test_private_tool_group_request_and_execution(tmp_path, role):
    agent, _, model = await make_agent(tmp_path, ECHO, changes={"permissions": {"owner": ["*"]}})
    try:
        await agent.receive(event(agent, role=role, scene="public_group", mention=True))
        await agent.drain()
        request = model.requests[0]
        fixed = text_parts(request.messages[0].parts)
        assert "echo-tool" not in fixed
        assert (
            fixed.index(RELATIONSHIP)
            < fixed.index("能看懂" if agent.features.supports_images else "会记住聊过的事")
            < fixed.index("Fictional persona")
        )
        assert "不说工具名" in RULES and "直接说做不到" in RULES
        status = next(
            text_parts(m.parts) for m in request.messages if "能力状态：" in text_parts(m.parts)
        )
        assert ("echo:" in status) == (role == "owner")
        assert ("echo" in {tool.name for tool in request.tools}) == (role == "owner")
        assert ("echo" in request.callable_tools) == (role == "owner")
        assert bool(agent.ledger.rows("invocation")) == (role == "owner")
        if role != "owner":
            result = next(m for m in model.requests[1].messages if m.role == "tool")
            assert text_parts(result.parts) == "对方没有使用这个能力的权限"
    finally:
        await finish(agent)


async def test_private_overview_owner_dm_and_publication(tmp_path):
    agent, _, model = await make_agent(
        tmp_path,
        changes={"permissions": {"owner": ["*"]}},
        conversations={
            "stranger_private": {
                "kind": "private",
                "scene": "stranger_private",
                "channel": "fake-channel",
            }
        },
    )
    try:
        for role, scene in [
            ("owner", "owner_private"),
            ("member", "stranger_private"),
            ("member", "public_group"),
        ]:
            if scene == "public_group":
                agent.config["abilities"] = {"public": ["echo"]}
            await agent.receive(event(agent, role=role, scene=scene, mention=True))
            await agent.drain()
        owner, other, published = model.requests
        assert "别人面前不提" in text_parts(owner.messages[0].parts)
        assert "echo-tool" not in text_parts(other.messages[0].parts)
        assert "echo-tool" in text_parts(published.messages[0].parts)
        assert "只有主人能请你做" in text_parts(published.messages[0].parts)
        assert "echo: permission" in str(published.messages)
        assert (
            "echo" in {t.name for t in published.tools} and "echo" not in published.callable_tools
        )
    finally:
        await finish(agent)


async def test_live_plugin_selection_changes_fixed_prefix_once(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    runtime = SimpleNamespace(
        home=tmp_path, agent=agent, clock=agent.clock, cid=agent.cid, host=agent.host
    )
    try:
        for operation in ("disable", None, "enable", None):
            if operation:
                plan = await companion_operation(
                    runtime, "plugins/plan", {"op": operation, "target": "echo-tool"}
                )
                await companion_operation(runtime, "plugins/apply", {"plan_id": plan["plan_id"]})
            await agent.receive(event(agent))
            await agent.drain()
        prefixes = [r.messages[0] for r in model.requests]
        assert prefixes[0] == prefixes[1] and prefixes[2] == prefixes[3]
        assert "echo-tool" not in text_parts(prefixes[0].parts)
        assert "echo-tool" in text_parts(prefixes[2].parts)
        assert all(m.cache_breakpoint for m in prefixes)
    finally:
        await finish(agent)


@pytest.mark.parametrize("private", [False, True])
async def test_disabled_tool_state_respects_role_privacy(tmp_path, private):
    grants = {"owner": ["*"], "member": [] if private else ["echo"]}
    agent, _, _ = await make_agent(tmp_path, changes={"permissions": grants})
    try:
        runtime = SimpleNamespace(
            home=tmp_path, agent=agent, clock=agent.clock, cid=agent.cid, host=agent.host
        )
        plan = await companion_operation(
            runtime, "plugins/plan", {"op": "disable", "target": "echo-tool"}
        )
        await companion_operation(runtime, "plugins/apply", {"plan_id": plan["plan_id"]})
        assert "echo" not in agent.ability_catalog().names
        for role in ("owner", "member"):
            incoming = event(agent, role=role, scene="public_group")
            _, status = await agent.tools(incoming.conversation, incoming.message.sender)
            assert ("echo: disabled" in status) == (role == "owner" or not private)
            if private and role != "owner":
                assert "echo:" not in status
    finally:
        await finish(agent)


async def test_selected_tool_startup_failure_respects_access_and_denies_calls(tmp_path):
    pid, name = "sample-tool", "sample_echo"
    template = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())
    tool = dict(template["contributes"]["tools"][0], name=name)
    plugin(
        tmp_path,
        pid,
        contributes={"tools": [tool]},
        source="""
class Plugin:
    async def start(self, ctx):
        await ctx.state.set({"code": "fictional_diagnostic"})
        raise RuntimeError("fictional_exception")
    async def stop(self):
        pass
""",
    )
    call = dict(ECHO["tool_calls"][0], tool=name)
    agent, _, model = await make_agent(
        tmp_path,
        dict(ECHO, tool_calls=[call]),
        changes={
            "plugins": {"echo-tool": {"enabled": True}, pid: {"enabled": True}},
            "tool_scopes": {name: {"group": []}},
        },
    )
    try:
        host, cid = agent.host, agent.cid
        host.configure(cid, plugins=agent.config["plugins"])
        assert (await host.apply(host.plan_start(cid, pid).plan_id))["failed"] == [pid]
        assert host.companion_state(cid).states[pid]["code"] == "fictional_diagnostic"
        group = event(agent, role="member", scene="public_group")
        _, status = await agent.tools(group.conversation, group.message.sender)
        assert name not in status
        assert agent.reason(group.message.sender, name) == "permission"
        incoming = event(agent)
        owner = incoming.message.sender
        assert agent.reason(owner, name, group.conversation) == "permission"
        await agent.receive(incoming)
        await agent.drain()
        request, reply = model.requests
        assert "echo" in request.callable_tools and name not in request.callable_tools
        assert name not in {spec.name for spec in request.tools}
        assert not agent.ledger.rows("invocation")
        assert "fictional_diagnostic" not in str(model.requests)
        assert "fictional_exception" not in str(model.requests)
        status = next(
            line
            for m in request.messages
            for line in text_parts(m.parts).splitlines()
            if line.startswith(f"{name}:")
        )
        assert status == f"{name}: start_failed 这个能力暂时维护中"
        result = next(m for m in reply.messages if m.role == "tool")
        assert text_parts(result.parts) == "这个能力暂时维护中"
        features = agent.features
        agent.features = features.model_copy(update={"supports_tools": False})
        assert agent.reason(owner, name) == "model_no_tools"
        agent.features = features
        runtime = SimpleNamespace(home=tmp_path, agent=agent, clock=agent.clock, cid=cid, host=host)
        plan = await companion_operation(runtime, "plugins/plan", {"op": "disable", "target": pid})
        await companion_operation(runtime, "plugins/apply", {"plan_id": plan["plan_id"]})
        assert not agent.config["plugins"][pid]["enabled"]
        assert name not in agent.ability_catalog().names
        assert agent.reason(owner, name) == "disabled"
    finally:
        await finish(agent)


async def test_no_role_tool_hidden_until_published_and_never_callable(tmp_path):
    agent, _, model = await make_agent(tmp_path, changes={"permissions": {}})
    try:
        for role, scene, public in [
            ("owner", "owner_private", False),
            ("member", "public_group", False),
            ("member", "public_group", True),
        ]:
            agent.config["abilities"] = {"public": ["echo"] if public else []}
            await agent.receive(event(agent, role=role, scene=scene, mention=True))
            await agent.drain()
            req = model.requests[-1]
            visible = role == "owner" or public
            assert ("现在私聊和群里都用不了" in text_parts(req.messages[0].parts)) == visible
            assert ("echo: permission" in str(req.messages)) == visible
            assert ("echo" in {s.name for s in req.tools}) == visible
            assert "echo" not in req.callable_tools
    finally:
        await finish(agent)


def test_status_lists_unpublished_private_abilities_and_advises_on_public_names(
    tmp_path, monkeypatch, capsys
):
    home, repo, _, config = make_home(tmp_path)
    manifest = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_text(encoding="utf-8"))
    path = repo / "plugins/echo-tool/plugin.json"
    path.parent.mkdir()
    path.write_text(json.dumps(manifest), encoding="utf-8")
    config["plugins"]["echo-tool"] = {"enabled": True, "config": {}}
    config["permissions"] = {"owner": ["*"], "member": [], "peer": [], "stranger": []}
    config["abilities"] = {"public": ["unknown_tool"]}
    target = home / "companions/companion_a/companion.yaml"
    write_yaml(target, config)
    monkeypatch.setattr(
        cli, "local_status", lambda selected: local_status(selected, repo_root=repo)
    )
    assert cli.main(["status", "--home", str(home)]) == 0
    assert "未公开的私人能力：echo" in capsys.readouterr().out
    config["permissions"]["owner"] = []
    write_yaml(target, config)
    assert cli.main(["status", "--home", str(home)]) == 0
    assert "echo（现在私聊和群里都用不了）" in capsys.readouterr().out
    config["abilities"]["public"].append("echo")
    write_yaml(target, config)
    assert cli.main(["status", "--home", str(home), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["companions"][0]["unpublished_private_abilities"] == []
    assert not any(n.get("ability") == "echo" for n in report["dialogue_notices"])
    config["permissions"]["member"] = ["echo"]
    write_yaml(target, config)
    assert cli.main(["status", "--home", str(home), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] and report["companions"][0]["unpublished_private_abilities"] == []
    assert {(n["ability"], n["code"]) for n in report["dialogue_notices"] if "ability" in n} == {
        ("unknown_tool", "ability_unknown"),
        ("echo", "ability_already_public"),
    }
