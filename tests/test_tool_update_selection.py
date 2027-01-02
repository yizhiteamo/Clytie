"""PLUGIN-02 H03. Model authority expires independently of the prompt."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from clytie.agent.policy import text_parts
from clytie.config import thaw
from clytie.plugin_host import PlanStale
from clytie.plugin_host.locking import MetadataLockTimeout, file_lock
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
from .test_tool_update_worker import hold_child_wait, observe_launches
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


async def fail_private_start(h, cid, directory):
    stage(directory)
    entry = directory / "plugin.py"
    candidate = entry.read_bytes()
    entry.write_bytes(b"raise RuntimeError()\n" + candidate)
    result = await h.update_tool(cid, PACKAGE)
    assert result.outcome == "failed" and not result.pending
    return candidate


async def test_private_failure_is_visible_only_after_candidate_cleanup(pilot, monkeypatch):
    agent, _, _ = pilot
    h, cid = agent.host, agent.cid
    actor = event(agent).message.sender
    old = h.runtimes[cid, PACKAGE].plugin
    echo = h.runtimes[cid, "echo-tool"]
    await echo.ctx.state.set({"status": "unavailable"})
    directory = h.home / "plugins" / PACKAGE
    stage(directory)
    entry = directory / "plugin.py"
    entry.write_bytes(b"raise RuntimeError()\n" + entry.read_bytes())
    launched = observe_launches(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    wait = asyncio.subprocess.Process.wait

    async def gated_wait(child):
        if launched and child is launched[0].child:
            entered.set()
            await release.wait()
        return await wait(child)

    monkeypatch.setattr(asyncio.subprocess.Process, "wait", gated_wait)
    task = asyncio.create_task(h.update_tool(cid, PACKAGE))
    try:
        await wait_for(lambda: task.done() or (entered.is_set() and h._cleanup_worker))
        assert not task.done()
        (candidate,) = launched
        await h.clock.advance_and_drain(5)
        await wait_for(task.done)
        result = await task
        assert result.outcome == "failed" and result.write == "none" and result.pending
        assert old.exited_cleanly and not candidate.process.reaped(candidate.child)
        assert not result.available and PACKAGE in h.pending_workers(cid)
        assert h.plugin_reason(cid, PACKAGE) is None
        assert h.plugin_reason(cid, PACKAGE, selected_only=True) is None
        assert "start_failed" not in h.plugin_warnings(cid)
        assert "unavailable" in h.plugin_warnings(cid)
        assert agent.reason(actor, TOOL) == "disabled"
        assert agent.reason(None, TOOL) == "permission"
        for plan in (h.plan_disable(cid, PACKAGE), h.plan_uninstall(cid, PACKAGE)):
            assert not plan.ok and not plan.steps
    finally:
        release.set()
    await candidate.reaper
    await candidate.reader
    assert candidate.process.reaped(candidate.child) and not result.pending
    assert h.plugin_reason(cid, PACKAGE) == agent.reason(actor, TOOL) == "start_failed"
    assert "start_failed" in h.plugin_warnings(cid)
    plan = h.plan_disable(cid, PACKAGE)
    assert plan.ok and plan.steps == (PACKAGE,)
    applied = await h.apply(plan.plan_id)
    assert applied["patch"] == {"plugins": {PACKAGE: {"enabled": False}}}
    assert applied["stopped"] == []
    assert h.plugin_reason(cid, PACKAGE) is None
    assert "unavailable" in h.plugin_warnings(cid)


@pytest.mark.parametrize(
    "restart, timeout",
    [
        pytest.param(False, None, id="False"),
        pytest.param(True, None, id="True"),
        pytest.param(False, "restore_A", id="restore_A"),
        pytest.param(True, "repair_B", id="repair_B"),
        pytest.param(False, "healthy", id="healthy"),
    ],
)
async def test_failed_switch_reason_tracks_explicit_lifecycle(pilot, restart, timeout):
    agent, _, _ = pilot
    h, cid = agent.host, agent.cid
    actor = event(agent).message.sender
    directory = h.home / "plugins" / PACKAGE
    entry, manifest = directory / "plugin.py", directory / "plugin.json"
    original = entry.read_bytes(), manifest.read_bytes()

    def check(reason):
        states = h.companion_state(cid).states
        assert PACKAGE not in states
        assert h.plugin_reason(cid, PACKAGE, selected_only=True) == (
            reason if reason == "start_failed" else None
        )
        assert any(r.key == TOOL for r in h.registrations(cid, "tool")) == (reason is None)
        assert agent.reason(actor, TOOL) == reason
        assert agent.reason(None, TOOL) == "permission"

    if timeout == "healthy":
        await h.apply(h.plan_disable(cid, PACKAGE).plan_id)
        check("disabled")
    else:
        candidate = await fail_private_start(h, cid, directory)
        check("start_failed")
        if timeout == "repair_B":
            entry.write_bytes(candidate)
        elif restart or timeout == "restore_A":
            entry.write_bytes(original[0])
            manifest.write_bytes(original[1])
    if timeout:
        versions = h._versions_path(cid)
        before = versions.read_bytes()
        plan = h.plan_enable(cid, PACKAGE)
        with file_lock(versions.with_suffix(".lock"), {"operation": "version_record"}):
            task = asyncio.create_task(h.apply(plan.plan_id))
            await wait_for(lambda: task.done() or h.runtimes[cid, PACKAGE].registrations)
            assert not task.done()
            runtime = h.runtimes[cid, PACKAGE]
            assert runtime.plugin.process.returncode is None
            await h.clock.advance_and_drain(5)
            await wait_for(task.done)
            with pytest.raises(MetadataLockTimeout) as caught:
                await task
        assert caught.value.enabled == () and caught.value.patch == {"plugins": {}}
        assert versions.read_bytes() == before
        assert runtime.status == "disabled" and runtime.plugin.exited_cleanly
        assert PACKAGE not in h.pending_workers(cid)
        assert h.events[-1].name == "plugin.disabled"
        assert h.events[-1].payload["reason"] == "version_record_timeout"
        assert h.settings[cid]["plugins"][PACKAGE]["enabled"] is (timeout != "healthy")
        assert (runtime.registrations, agent.reason(actor, TOOL)) == ((), "disabled")
        check("disabled")
        if timeout == "healthy":
            assert PACKAGE not in h.plan_disable(cid, PACKAGE).steps
            return
        assert PACKAGE in h.plan_disable(cid, PACKAGE).steps
    if restart:
        await enable(h, PACKAGE)
        check(None)
    disabled = await h.apply(h.plan_disable(cid, PACKAGE).plan_id)
    assert disabled["patch"]["plugins"][PACKAGE]["enabled"] is False
    assert h.settings[cid]["plugins"][PACKAGE]["enabled"] is False
    assert h.runtimes[cid, PACKAGE].status == "disabled"
    check("disabled")
    assert any(f["point"] == "update_start" for f in h.failures)


@pytest.mark.parametrize("action", ["disable", "restart", "uninstall"])
async def test_version_timeout_outlives_start_cleanup(pilot, monkeypatch, action):
    agent, _, _ = pilot
    h, cid = agent.host, agent.cid
    directory = h.home / "plugins" / PACKAGE
    entry = directory / "plugin.py"
    if action == "uninstall":
        # Enabled intent without a preceding failure must not imply settlement.
        await h.apply(h.plan_disable(cid, PACKAGE).plan_id)
        h.configure(cid, plugins={PACKAGE: {"enabled": True}})
        assert PACKAGE not in h.states.get(cid, {})
    else:
        candidate = await fail_private_start(h, cid, directory)
        entry.write_bytes(candidate)
    versions = h._versions_path(cid)
    before = versions.read_bytes()
    plan = h.plan_enable(cid, PACKAGE)
    with file_lock(versions.with_suffix(".lock"), {"operation": "version_record"}):
        task = asyncio.create_task(h.apply(plan.plan_id))
        await wait_for(lambda: task.done() or h.runtimes[cid, PACKAGE].registrations)
        assert not task.done()
        runtime = h.runtimes[cid, PACKAGE]
        worker = runtime.plugin
        child = worker.child
        with hold_child_wait(monkeypatch, child) as waiting:
            await h.clock.advance_and_drain(5)
            await wait_for(waiting.is_set)
            assert child.returncode == 0 and not worker.process.reaped(child)
            await h.clock.advance_and_drain(5)
            await wait_for(task.done)
            with pytest.raises(MetadataLockTimeout):
                await task
            assert PACKAGE in h.pending_workers(cid) and not runtime.registrations
            snapshot = h.companion_state(cid)
            for p in [h.plan_disable(cid, PACKAGE), h.plan_uninstall(cid, PACKAGE)]:
                assert not p.ok and not p.steps
            if action == "uninstall":
                stale = h.plan_disable(cid, PACKAGE)
                assert PACKAGE not in stale.steps
            else:
                assert PACKAGE not in snapshot.states
    await worker.reaper
    await worker.reader
    assert worker.exited_cleanly and worker.process.reaped(child)
    assert versions.read_bytes() == before
    if action == "restart":
        # No intervening status read. A new startup error must own its own state.
        entry.write_bytes(b"raise RuntimeError()\n")
        assert (await h.apply(h.plan_enable(cid, PACKAGE).plan_id))["failed"] == [PACKAGE]
        assert h.runtimes[cid, PACKAGE].status == "start_failed"
        assert PACKAGE not in h.states.get(cid, {})
        assert h.plugin_reason(cid, PACKAGE) == "start_failed"
        return
    if action == "uninstall":
        with pytest.raises(PlanStale):
            await h.apply(stale.plan_id)
        plan = h.plan_uninstall(cid, PACKAGE)
        assert plan.config_patch["plugins"][PACKAGE]["approved_permissions"] is None
    else:
        msg = event(agent)
        _, text = await agent.tools(msg.conversation, msg.message.sender)
        assert f"{TOOL}: disabled" in text
        assert agent.reason(None, TOOL) == "permission"
        assert PACKAGE not in h.companion_state(cid).states
        assert PACKAGE not in snapshot.states
        assert PACKAGE not in h.states.get(cid, {})
        plan = h.plan_disable(cid, PACKAGE)
    assert plan.steps == (PACKAGE,)
    result = await h.apply(plan.plan_id)
    assert result["patch"]["plugins"][PACKAGE]["enabled"] is False
    assert result["stopped"] == []
    if action == "uninstall":
        assert result["patch"]["plugins"][PACKAGE]["approved_permissions"] is None
    assert entry.is_file() and versions.read_bytes() == before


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
