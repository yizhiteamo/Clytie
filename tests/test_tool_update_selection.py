"""PLUGIN-02 H03. Model authority expires independently of the prompt."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from clytie.agent.policy import text_parts
from clytie.config import thaw
from clytie.sdk.types import ModelTurn

from .host_helpers import enable
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import ScriptModel, event, finish, make_agent
from .test_agent_judgment import group
from .test_agent_model_usage import usages
from .test_agent_prewrite import draft, prompt
from .test_isolated_tools import wait_for
from .test_model_outage import audits, failure
from .test_model_routing import install as install_routes
from .test_task_ack import tool_turn
from .test_tool_update_joint import begin_update
from .tool_update_helpers import PACKAGE, TOOL, install, select, stage, turn

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


@pytest.fixture
async def pilot(tmp_path, monkeypatch):
    select(monkeypatch)
    directory = install(tmp_path)
    path = directory / "plugin.json"
    data = json.loads(path.read_bytes())
    schema = data["contributes"]["tools"][0]["parameters"]
    schema["properties"]["text"]["x-clytie-sensitive"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    agent, _, model = await make_agent(
        tmp_path,
        changes={
            "plugins": {"echo-tool": {"enabled": True}, PACKAGE: {"enabled": True}},
            "permissions": {"owner": ["*"], "member": ["echo", TOOL]},
            "model_outage": {"retry_backoff_seconds": [2]},
        },
    )
    h = agent.host
    try:
        original = (await enable(h, PACKAGE)).plugin

        async def publish():
            stage(directory)
            result = await h.update_tool(agent.cid, PACKAGE)
            assert result.outcome == "published" and result.available, result.error
            current = h.runtimes[agent.cid, PACKAGE].plugin
            assert current is not original
            spy = AsyncMock(wraps=current.request)
            monkeypatch.setattr(current, "request", spy)
            return spy

        yield agent, model, publish
    finally:
        await finish(agent)


@pytest.mark.parametrize("restart", [False, True])
async def test_failed_switch_reason_tracks_explicit_lifecycle(pilot, restart):
    agent, _, _ = pilot
    h, cid = agent.host, agent.cid
    actor = event(agent).message.sender
    directory = h.home / "plugins" / PACKAGE
    entry, manifest = directory / "plugin.py", directory / "plugin.json"
    original = entry.read_bytes(), manifest.read_bytes()

    def check(reason):
        states = h.companion_state(cid).states
        assert states.get(PACKAGE, {}).get("status") == (
            reason if reason == "start_failed" else None
        )
        assert any(r.key == TOOL for r in h.registrations(cid, "tool")) == (reason is None)
        assert agent.reason(actor, TOOL) == reason
        assert agent.reason(None, TOOL) == "permission"

    stage(directory)
    entry.write_bytes(b"raise RuntimeError()\n" + entry.read_bytes())
    result = await h.update_tool(cid, PACKAGE)
    assert result.outcome == "failed" and not result.pending
    check("start_failed")
    if restart:
        entry.write_bytes(original[0])
        manifest.write_bytes(original[1])
        await enable(h, PACKAGE)
        check(None)
    disabled = await h.apply(h.plan_disable(cid, PACKAGE).plan_id)
    assert disabled["patch"]["plugins"][PACKAGE]["enabled"] is False
    assert h.runtimes[cid, PACKAGE].status == "disabled"
    check("disabled")
    assert any(f["point"] == "update_start" for f in h.failures)


def results(request):
    return [(m.tool_call_id, text_parts(m.parts)) for m in request.messages if m.role == "tool"]


async def test_adopted_prewrites_and_followups_never_retarget_mixed_calls(pilot):
    agent, model, publish = pilot
    await enable(agent.host, "chat-timing")
    mixed = turn()
    mixed["tool_calls"].extend(tool_turn("", "control")["tool_calls"])
    model.turns.extend([mixed, turn(call_id="again")])
    item = group(agent, "fictional request", mention=True)
    await agent.receive(item)
    prepared = draft(agent, item)
    await prepared.task
    (initial,) = model.requests
    assert TOOL in initial.callable_tools and f"{TOOL}: available" in prompt(initial)
    try:
        spy = await publish()
    finally:
        await agent.clock.advance_and_drain(3)
    await agent.drain()
    _, second, last = model.requests
    for request in (second, last):
        assert request.messages[: len(initial.messages)] == initial.messages
        assert request.tools == initial.tools and TOOL not in request.callable_tools
        assert "echo" in request.callable_tools
    assert results(last) == [
        ("sample_call", "这个能力暂时维护中"),
        ("control", "sample"),
        ("again", "这个能力暂时维护中"),
    ]
    assert [r["prepared"] for r in usages(agent)] == [True, False, False]
    assert {r["trace_id"] for r in usages(agent)} == {prepared.trace}
    assert agent.ledger.get("record", prepared.trace)["delivery_status"] == "sent"
    assert [r["tool"] for r in agent.ledger.rows("invocation")] == ["echo"]
    spy.assert_not_called()


async def test_legacy_retry_and_fallback_drop_only_expired_definition(pilot, monkeypatch):
    agent, primary, publish = pilot
    manifest = agent.host.manifests["fake-model"]
    data = thaw(manifest.data)
    data["requires"]["sdk"] = ">=0.26,<1"
    agent.host.manifests["fake-model"] = replace(manifest, data=data)
    primary.turns.extend([tool_turn("", "control"), failure(), failure()])
    fallback = ScriptModel(turn())
    install_routes(agent, fallback)
    record = Mock(wraps=agent.prefix_trace.record)
    monkeypatch.setattr(agent.prefix_trace, "record", record)
    waiting = asyncio.Event()
    retry = agent.model_outage.wait_retry

    async def signal(*args):
        waiting.set()
        return await retry(*args)

    monkeypatch.setattr(agent.model_outage, "wait_retry", signal)
    trace = await agent.receive(event(agent))
    await wait_for(waiting.is_set)
    try:
        spy = await publish()
    finally:
        await agent.clock.advance_and_drain(2)
    await agent.drain()
    _, before, after = primary.requests
    assert before.callable_tools is None and TOOL in {s.name for s in before.tools}
    assert after == before.model_copy(update={"tools": [t for t in before.tools if t.name != TOOL]})
    routed, final = fallback.requests
    assert routed == after
    assert record.call_args_list[2].args[0] is routed
    assert TOOL not in {s.name for s in final.tools} and final.callable_tools is None
    assert results(final) == [("control", "sample"), ("sample_call", "这个能力暂时维护中")]
    assert [r["backend"] for r in usages(agent)] == ["model", "model", "model:2", "model:2"]
    assert [r["attempt"] for r in audits(agent, "model.retry")] == [1]
    assert agent.ledger.get("record", trace)["model_calls"] == 4
    assert [r["tool"] for r in agent.ledger.rows("invocation")] == ["echo"]
    spy.assert_not_called()


async def test_pre_dispatch_switch_keeps_late_result_binding_across_skipped_route(
    pilot, monkeypatch
):
    agent, primary, publish = pilot
    entered, release = asyncio.Event(), asyncio.Event()
    invoke = agent._invoke_model

    async def delayed(method, *args, **kwargs):
        if method == "generate" and not entered.is_set():
            assert TOOL in args[0].callable_tools
            entered.set()
            await release.wait()
        return await invoke(method, *args, **kwargs)

    monkeypatch.setattr(agent, "_invoke_model", delayed)
    marker = "fictional late private tool argument"

    async def late(request, token):
        return ModelTurn(
            usage={"output_tokens": 7},
            tool_calls=turn(marker)["tool_calls"],
            **failure("invalid_response"),
        )

    primary.turns.append(failure("invalid_request"))
    fallback, skipped = ScriptModel(late), ScriptModel(tools=False)
    install_routes(agent, fallback, skipped)
    route = agent.routing.run
    observed = []

    async def cancel_after_routing(call, purpose, request, *args, **kwargs):
        result = await route(call, purpose, request, *args, **kwargs)
        observed.append(call)
        agent.kernel.tokens[request.trace_id].cancel("cancelled")
        return result

    monkeypatch.setattr(agent.routing, "run", cancel_after_routing)
    trace = await agent.receive(event(agent))
    try:
        await wait_for(entered.is_set)
        spy = await publish()
    finally:
        release.set()
    await agent.drain()
    await asyncio.gather(*tuple(agent.kernel.delivery.background))
    (first,) = primary.requests
    assert f"{TOOL}: available" in prompt(first)
    assert TOOL in {s.name for s in first.tools} and TOOL not in first.callable_tools
    assert fallback.requests == [first]
    assert not skipped.requests
    (actual,) = observed
    assert actual.sent_request is fallback.requests[0]
    assert TOOL not in {s.name for s in actual.execution_tools}
    (row,) = usages(agent)
    assert (row["backend"], row["timing"], row["output_tokens"]) == ("model:2", "late", 7)
    assert row["fallback_from"] == [
        {"backend": "model", "code": "invalid_request"},
        {"backend": "model:3", "code": "disabled"},
    ]
    (audit,) = audits(agent, "model.late_result")
    assert audit["content"]["tool_calls"][0]["arguments"] == {"text": "[redacted]"}
    assert marker not in str(agent.ledger.rows("audit"))
    assert agent.ledger.get("record", trace)["exec_status"] == "cancelled"
    assert not agent.ledger.rows("invocation")
    spy.assert_not_called()


async def test_same_worker_reopens_only_to_unexpired_selections(pilot):
    agent, model, _ = pilot
    used = asyncio.Event()
    reopen = asyncio.Event()
    worker = agent.host.runtimes[agent.cid, PACKAGE].plugin

    async def during_pause(req, token):
        await used.wait()
        return ModelTurn(usage={}, **turn("too late", "lost"))

    async def after_pause(req, token):
        await reopen.wait()
        return ModelTurn(usage={}, **turn("after", "original"))

    model.turns.extend([turn("before"), during_pause, after_pause, after_pause])
    first = await agent.receive(event(agent))
    update = None
    try:
        await wait_for(lambda: len(model.requests) == 2)
        other = await agent.receive(group(agent, "independent", mention=True))
        await wait_for(lambda: len(model.requests) == 3)
        assert all(TOOL in r.callable_tools for r in model.requests)
        update = await begin_update(agent.host, agent.cid)
        # A fresh permission denial and a hidden tool still take precedence.
        stranger = event(agent, role="stranger", scene="public_group")
        _, status = await agent.tools(stranger.conversation, stranger.message.sender)
        assert f"{TOOL}: permission" in status
        agent.config["permissions"]["member"].remove(TOOL)
        _, hidden = await agent.tools(stranger.conversation, stranger.message.sender)
        assert f"{TOOL}:" not in hidden
        assert TOOL not in {t.name for t in agent.scene_tools(hide_private=True)}
        agent.config["permissions"]["member"].append(TOOL)
        used.set()
        await wait_for(lambda: len(model.requests) == 4)
        denied = model.requests[-1]
        assert denied.trace_id == first and TOOL not in denied.callable_tools
        assert results(denied)[-1] == ("lost", "这个能力暂时维护中")
        update.cancel()
        with pytest.raises(asyncio.CancelledError):
            await update
        assert agent.host.runtimes[agent.cid, PACKAGE].plugin is worker
        assert agent.host.last_tool_update.available
    finally:
        if update and not update.done():
            update.cancel()
            await asyncio.gather(update, return_exceptions=True)
        used.set()
        reopen.set()
    await agent.drain()
    assert [r["trace_id"] for r in agent.ledger.rows("invocation")] == [first, other]
    last = {r.trace_id: r for r in model.requests}
    assert TOOL not in last[first].callable_tools
    assert results(last[first])[-1] == ("original", "这个能力暂时维护中")
    assert TOOL in last[other].callable_tools
    assert results(last[other]) == [("original", "1.0.0:after")]
