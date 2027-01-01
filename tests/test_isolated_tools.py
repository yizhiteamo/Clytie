"""离线试点：真实进程、账本、模型工具循环和假平台收据。"""

import asyncio
import json
import os
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from clytie.agent.policy import text_parts
from clytie.agent.service import Capability
from clytie.backup.coordination import run_sync
from clytie.clock import SystemClock
from clytie.kernel.ledger import Ledger
from clytie.kernel.query import task_view
from clytie.plugin_host import PlanStale, PluginHost
from clytie.plugin_host.locking import process_identity
from clytie.sdk.types import ModelTurn

from .host_helpers import ROOT, enable, host, plugin
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_agent import ScriptModel
from .test_config import write_yaml
from .test_storage_agent_lifecycle import echo_home, inbound, ready_runtime
from .test_task_ack import tool_turn


def install_probe(home):
    manifest = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())
    manifest.update(id="probe-tool", name="probe-tool")
    manifest["contributes"]["tools"][0].update(name="probe", factory="create_probe")
    source = Path(__file__).with_name("isolated_probe.py").read_text(encoding="utf-8")
    directory = plugin(home, "probe-tool", source, **manifest).parent
    (directory / "host_pid").write_text(str(os.getpid()), encoding="ascii")
    return directory


def probe_home(tmp_path):
    home = echo_home(tmp_path)
    install_probe(home)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["plugins"]["probe-tool"] = {"enabled": True, "config": {}}
    write_yaml(path, config)
    return home


def select(monkeypatch):
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"echo-tool", "probe-tool"}))


def observe_echo(worker, monkeypatch):
    """只统计从原版工具进程收到的答复。"""
    replies = []
    send = worker.request

    async def observe(op, *args, **kwargs):
        result = await send(op, *args, **kwargs)
        replies.append(op)
        return result

    monkeypatch.setattr(worker, "request", observe)
    return replies


def request(text="ok"):
    turn = tool_turn("", arguments={"text": text})
    turn["tool_calls"][0]["tool"] = "probe"
    return turn


def script(runtime, *turns):
    model = ScriptModel(*turns)
    runtime.agent.features = model.features()
    runtime.agent.model.generate = model.generate
    return model


async def wait_for(predicate):
    # 仅防止真实进程故障挂住测试，不推进业务时钟。
    clock = SystemClock()
    deadline = clock.monotonic() + PROCESS_WAIT_TIMEOUT
    while not predicate():
        assert clock.monotonic() < deadline, predicate
        await clock.sleep(0.005)


async def check_exit(worker):
    def exited():
        try:
            process_identity(worker.pid)
        except OSError:
            return worker.process.returncode is not None
        return False

    await wait_for(exited)
    assert not worker.busy


async def delivered(runtime, trace, text):
    ledger = runtime.kernel.ledger
    if job := runtime.kernel.queued.get(trace):
        await wait_for(job.done)
        await job
    record = await run_sync(ledger, ledger.get, "record", trace)
    task = await run_sync(ledger, lambda: task_view(ledger, record, full=True))
    assert task["exec_status"] == "ok" and task["delivery_status"] == "sent"
    channel = next(iter(runtime.channels.values()))
    (sent,) = [i for i in channel.sent if i.trace_id == trace and text in text_parts(i.parts)]
    (delivery,) = [d for d in task["deliveries"] if d["intent_id"] == sent.intent_id]
    (attempt,) = delivery["attempts"]
    assert attempt["status"] == attempt["receipt"]["status"] == "sent"
    assert attempt["intent_id"] == attempt["receipt"]["intent_id"] == sent.intent_id
    assert (
        attempt["receipt"]["platform_message_id"] == f"fake-message-{channel.sent.index(sent) + 1}"
    )
    return task


def tool_message(req):
    return next(text_parts(m.parts) for m in reversed(req.messages) if m.role == "tool")


async def settled(runtime):
    kernel = runtime.kernel
    await runtime.agent.drain()
    await wait_for(lambda: runtime.storage_owner.status()["finalizers"] == 1)
    assert not kernel.task_slots.pending and not kernel.task_slots.running
    assert not kernel.finalizations and not kernel.tasks


@pytest.mark.parametrize("pending", [False, True])
async def test_factory_hang_expires_before_registration(tmp_path, monkeypatch, pending):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    (directory / "block_factory").touch()
    h = host(tmp_path)
    plan = h.plan_enable("companion_a", "probe-tool")
    assert plan.ok and not (directory / "load").exists()
    starting = asyncio.create_task(h.apply(plan.plan_id))
    reap = None
    try:
        await wait_for(lambda: (directory / "start").exists() or starting.done())
        assert not starting.done()
        h.clock.advance(8)
        (directory / "continue_start").touch()
        await wait_for(lambda: (directory / "factory").exists() or starting.done())
        assert not starting.done() and not h.registrations("companion_a", "tool")
        worker = h.runtimes["companion_a", "probe-tool"].plugin
        if pending:
            reap = worker.process.reap_worker

            async def fail(**kwargs):
                raise OSError("fictional failure")

            monkeypatch.setattr(worker.process, "reap_worker", fail)
        h.clock.advance(2)
        if pending:
            await wait_for(
                lambda: any(m == "plugin.worker_exit_pending" for _, m, _ in h.log.entries)
            )
            await h.clock.advance_and_drain(5)
        await wait_for(starting.done)
        assert (await starting)["failed"] == ["probe-tool"]
        assert not h.registrations("companion_a", "tool")
        (pid,) = (directory / "load").read_text().splitlines()
        assert int(pid) != os.getpid()
        if pending:
            retry = h.plan_enable("companion_a", "probe-tool")
            assert (await h.apply(retry.plan_id))["failed"] == ["probe-tool"]
            assert not h.plan_uninstall("companion_a", "probe-tool").ok
            for _ in range(2):
                closing = asyncio.create_task(h.close())
                await h.clock.advance_and_drain(10)
                await wait_for(closing.done)
                assert process_identity(int(pid))["pid"] == worker.pid
                assert "probe-tool" in (await closing)["companion_a"]["not_stopped"]
                assert not h.plan_uninstall("companion_a", "probe-tool").ok
        else:
            with pytest.raises(OSError):
                process_identity(int(pid))
    finally:
        (directory / "continue_start").touch()
        (directory / "release").touch()
        if reap:
            await reap()
            await worker.join()
        result = await h.close()
    assert not result["companion_a"]["not_stopped"]
    if pending:
        await check_exit(worker)


async def test_start_failure_requires_current_worker_wait_and_cleanup(tmp_path, monkeypatch):
    select(monkeypatch)
    path = install_probe(tmp_path) / "plugin.py"
    # Exit cleanly inside the probe's child-only guard, before registration.
    source = path.read_text(encoding="utf-8").replace('mark("factory")', "os._exit(0)")
    path.write_text(source, encoding="utf-8")
    h = host(tmp_path)
    cid, target = "companion_a", "probe-tool"
    h.configure(cid, plugins={target: {"enabled": True}})
    waited = []
    interrupted, retrying, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    wait = asyncio.subprocess.Process.wait

    async def observe_wait(process):
        if waited and process is not waited[0]:
            if not interrupted.is_set():
                interrupted.set()
                raise OSError("fictional wait failure")
            retrying.set()
            await release.wait()
        result = await wait(process)
        waited.append(process)
        return result

    async def fail_start():
        start = asyncio.create_task(h.apply(h.plan_start(cid, target).plan_id))
        await wait_for(start.done)
        assert (await start)["failed"] == [target]
        worker = h.runtimes[cid, target].plugin
        await check_exit(worker)
        assert worker.process.returncode == 0 and not h.registrations(cid, "tool")
        return worker

    def check_blocked():
        assert target in h.pending_workers(cid)
        assert not h.plan_disable(cid, target).ok
        assert not h.plan_uninstall(cid, target).ok
        assert h.settings[cid]["plugins"][target]["enabled"]

    monkeypatch.setattr(asyncio.subprocess.Process, "wait", observe_wait)
    second = retry = None
    try:
        first = await fail_start()
        assert waited == [first.process._process]
        old = h.plan_disable(cid, target)
        second = await fail_start()
        assert second is not first and interrupted.is_set()
        assert old.ok and old.steps == (target,)
        with pytest.raises(PlanStale):
            await h.apply(old.plan_id)
        await first.process.reap_worker()
        assert waited == [first.process._process] * 2
        check_blocked()
        retry = asyncio.create_task(second.process.reap_worker())
        await wait_for(retrying.is_set)
        check_blocked()
        release.set()
        await wait_for(retry.done)
        await retry
        assert waited[-1] is second.process._process
        # A successful wait alone cannot stand in for successful package cleanup.
        with monkeypatch.context() as patch:
            cancelled = asyncio.get_running_loop().create_future()
            cancelled.cancel()
            patch.setattr(second, "reaper", cancelled)
            check_blocked()
            failed = asyncio.get_running_loop().create_future()
            failed.set_exception(OSError("fictional cleanup failure"))
            patch.setattr(second, "reaper", failed)
            check_blocked()
        plan = h.plan_disable(cid, target)
        assert plan.ok and plan.steps == (target,)
        result = await h.apply(plan.plan_id)
        assert result["stopped"] == []
        assert result["patch"] == {"plugins": {target: {"enabled": False}}}
    finally:
        release.set()
        if retry:
            await asyncio.gather(retry, return_exceptions=True)
        elif second:
            await second.process.reap_worker()
        await h.close()


async def test_unresponsive_stop_reports_failure_and_reaps_worker(tmp_path, monkeypatch):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    (directory / "block_stop").touch()
    h = host(tmp_path)
    worker = (await enable(h, "probe-tool")).plugin
    closing = asyncio.create_task(h.close())
    try:
        await wait_for((directory / "stop").exists)
        assert not h.registrations("companion_a", "tool")
        await h.clock.advance_and_drain(9)
        assert not closing.done() and worker.process.returncode is None
        h.clock.advance(1)
        await wait_for(closing.done)
        failure = (await closing)["companion_a"]["not_stopped"]["probe-tool"]
        assert failure["error"] == "TimeoutError"
        await check_exit(worker)
    finally:
        (directory / "release").touch()
        await closing


async def test_echo_delivery_and_probe_lifetime(tmp_path, monkeypatch):
    select(monkeypatch)
    loaded = []
    load = PluginHost._entry

    def observe(manifest, serial):
        loaded.append(manifest.id)
        return load(manifest, serial)

    monkeypatch.setattr(PluginHost, "_entry", staticmethod(observe))
    async with ready_runtime(tmp_path, home_factory=probe_home) as rt:
        probe = rt.host.runtimes[rt.cid, "probe-tool"].plugin
        echo = rt.host.runtimes[rt.cid, "echo-tool"].plugin
        assert len({os.getpid(), probe.pid, echo.pid}) == 3
        replies = observe_echo(echo, monkeypatch)
        model = script(rt, tool_turn(""), {"finish": "stop", "text": "fictional done"})
        trace = await rt.agent.receive(inbound(rt))
        task = await delivered(rt, trace, "fictional done")
        assert task["kind"] == "task" and task["task_id"]
        assert replies == ["idempotency_key", "prepare", "execute"]
        assert [e.name for e in rt.kernel.events].count("task.started") == 1
        assert task["model_calls"] == len(model.requests) == 2 and task["tool_rounds"] == 1
        (invocation,) = task["content"]["invocations"]
        assert invocation["tool"] == "echo" and invocation["result"]["status"] == "ok"
        assert tool_message(model.requests[1]) == invocation["result"]["content"] == "sample"
        for _ in range(2):
            model.turns.append(request())
            await delivered(rt, await rt.agent.receive(inbound(rt)), "fictional reply")
        await settled(rt)
        assert not PluginHost._offline_tools.intersection(loaded)
    directory = rt.home / "plugins/probe-tool"
    for stage in ("load", "init", "start", "factory", "key", "prepare", "execute", "stop"):
        count = 2 if stage in ("key", "prepare", "execute") else 1
        assert (directory / stage).read_text().splitlines() == [str(probe.pid)] * count
    await check_exit(probe)
    await check_exit(echo)
    assert rt.storage_owner.status()["finalizers"] == 0


@pytest.mark.parametrize("stage", ["key", "prepare"])
async def test_chat_and_other_process_before_claim_timeout(tmp_path, monkeypatch, stage):
    select(monkeypatch)
    async with ready_runtime(tmp_path, home_factory=probe_home) as rt:
        ledger = rt.kernel.ledger
        probe = rt.host.runtimes[rt.cid, "probe-tool"].plugin
        directory = rt.home / "plugins/probe-tool"
        assert rt.kernel.queue.maximum >= 2 and rt.storage_owner.finalizer_capacity >= 3

        async def first(req, cancel):
            return ModelTurn(
                **request("key" if stage == "key" else "budget"),
                usage={"input_tokens": 12, "output_tokens": 7},
            )

        model = script(
            rt,
            first,
            {"finish": "stop", "text": "ordinary chat"},
            tool_turn(""),
            {"finish": "stop", "text": "other tool done"},
        )
        incoming = inbound(rt)
        trace = await rt.agent.receive(incoming)
        blocked = rt.kernel.queued[trace]
        await wait_for(lambda: (directory / "key").exists() or blocked.done())
        if stage == "prepare":
            rt.clock.advance(8)
            (directory / "release").touch()
            await wait_for(lambda: (directory / "prepare").exists() or blocked.done())
        assert (directory / stage).exists() and not blocked.done()
        for expected in ("ordinary chat", "other tool done"):
            other = await rt.agent.receive(inbound(rt, scene="public_group", mention=True))
            task = await delivered(rt, other, expected)
            if expected == "ordinary chat":
                assert task["kind"] == "chat" and task["model_calls"] == 1
            else:
                assert task["tool"] == "echo" and tool_message(model.requests[-1]) == "sample"
        rt.clock.advance(9 - rt.clock.monotonic())
        await rt.clock.drain()
        assert not blocked.done() and probe.busy
        rt.clock.advance(1)
        task = await delivered(rt, trace, "fictional reply")
        assert task["kind"] == "chat" and not task["content"]["invocations"]
        assert task["content"]["inbound"] and not (directory / "execute").exists()
        assert model.requests[-1].trace_id == trace
        assert tool_message(model.requests[-1]) == "工具响应超时"
        audits = [
            a for a in await run_sync(ledger, ledger.rows, "audit") if a.get("trace_id") == trace
        ]
        usage = [a for a in audits if a["kind"] == "model.usage"]
        assert (usage[0]["input_tokens"], usage[0]["output_tokens"]) == (12, 7)
        assert not any(a["kind"] in ("agent.failed", "model.failed") for a in audits)
        assert not rt.host.is_active(rt.cid, "probe-tool")
        await check_exit(probe)
        await settled(rt)


async def test_worker_lost_after_prepare_does_not_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"probe-tool"}))
    async with ready_runtime(tmp_path, home_factory=probe_home) as rt:
        worker = rt.host.runtimes[rt.cid, "probe-tool"].plugin
        prepare = Capability.prepare

        async def lose_worker(self, *args):
            plan = await prepare(self, *args)
            worker.process._process.kill()
            await wait_for(worker.reader.done)
            await check_exit(worker)
            return plan

        monkeypatch.setattr(Capability, "prepare", lose_worker)
        model = script(rt, request())
        task = await delivered(rt, await rt.agent.receive(inbound(rt)), "fictional reply")
        assert not rt.host.is_active(rt.cid, "probe-tool")
        assert not task["content"]["invocations"]
        assert task["kind"] == "chat" and task["task_id"] is None
        assert not any(e.name == "task.started" for e in rt.kernel.events)
        assert not (rt.home / "plugins/probe-tool/execute").exists()
        assert tool_message(model.requests[-1]) == "工具暂时不可用"
        await settled(rt)


@pytest.mark.parametrize("delay_eof", [True, False])
async def test_exit_while_claim_is_queued(tmp_path, monkeypatch, delay_eof):
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"probe-tool"}))
    async with ready_runtime(tmp_path, home_factory=probe_home) as rt:
        owner, ledger = rt.storage_owner, rt.kernel.ledger
        worker = rt.host.runtimes[rt.cid, "probe-tool"].plugin
        slots = Mock(wraps=rt.kernel.task_slots.request)
        monkeypatch.setattr(rt.kernel.task_slots, "request", slots)
        line = worker.process.worker_line
        eof, resume = asyncio.Event(), asyncio.Event()

        async def read():
            data = await line()
            if not data and delay_eof:
                eof.set()
                await resume.wait()
            return data

        monkeypatch.setattr(worker.process, "worker_line", read)
        guard = Capability.claim_guard
        release = threading.Event()
        blocker = None

        def queue_claim(self, plan):
            nonlocal blocker
            signal = guard(self, plan)
            # 在领取前插入一条普通命令，让真实领取带着原信号排队。
            blocker = owner.submit(lambda *_: release.wait(PROCESS_WAIT_TIMEOUT))
            return signal

        monkeypatch.setattr(Capability, "claim_guard", queue_claim)
        model = script(rt, request())
        try:
            trace = await rt.agent.receive(inbound(rt))
            await wait_for(
                lambda: (
                    blocker is not None
                    and blocker.phase == "running"
                    and owner.status()["queued"] == 1
                )
            )
            worker.process._process.kill()
            await check_exit(worker)
            await wait_for(eof.is_set if delay_eof else worker.reader.done)
            assert worker.reader.done() is not delay_eof
            release.set()
            assert await blocker.result()
            # FIFO 读回时领取已裁决，暂缓的 EOF 尚未交给宿主。
            assert not await run_sync(ledger, ledger.rows, "invocation")
            assert worker.withdrawn.cancelled
        finally:
            release.set()
            resume.set()
        task = await delivered(rt, trace, "fictional reply")
        assert task["kind"] == "chat" and task["task_id"] is None
        slots.assert_not_called()
        assert not any(e.name == "task.started" for e in rt.kernel.events)
        assert not any(i["status_reaction"] for i in await run_sync(ledger, ledger.intents, trace))
        assert not (rt.home / "plugins/probe-tool/execute").exists()
        assert tool_message(model.requests[-1]) == "工具暂时不可用"
        await settled(rt)
    assert owner.status()["finalizers"] == 0


async def test_exit_keeps_invocation_and_snapshot_but_removes_tool(tmp_path, monkeypatch):
    select(monkeypatch)
    async with ready_runtime(tmp_path, home_factory=probe_home) as rt:
        probe = rt.host.runtimes[rt.cid, "probe-tool"].plugin
        echo = rt.host.runtimes[rt.cid, "echo-tool"].plugin
        retry = request()
        retry["tool_calls"][0]["call_id"] = "second"
        model = script(rt, request("exit"), retry, {"finish": "stop", "text": "tool failed"})
        # 另一会话已选好工具，首次交出模型请求前，当前会话使同一工具失效。
        entered, release = asyncio.Event(), asyncio.Event()
        build = rt.agent.context.build

        async def pause(conversation, *args, **kwargs):
            context = await build(conversation, *args, **kwargs)
            if conversation.kind == "group" and "probe" in kwargs["available_tools"]:
                entered.set()
                await release.wait()
            return context

        monkeypatch.setattr(rt.agent.context, "build", pause)
        overlap = await rt.agent.receive(inbound(rt, scene="public_group", mention=True))
        try:
            await wait_for(entered.is_set)
            trace = await rt.agent.receive(inbound(rt))
            task = await delivered(rt, trace, "tool failed")
            await check_exit(probe)
            first, second, third = model.requests
        finally:
            release.set()
        assert (rt.home / "plugins/probe-tool/execute").read_text().splitlines() == [str(probe.pid)]
        (invocation,) = task["content"]["invocations"]
        assert invocation["result"]["status"] == "error"
        assert not rt.host.is_active(rt.cid, "probe-tool")
        assert "probe" in first.callable_tools and "probe" not in second.callable_tools
        assert "probe: available" in str(second.messages)
        assert tool_message(third) == "这个能力已停用" and "probe" not in third.callable_tools
        await delivered(rt, overlap, "fictional reply")
        assert len(model.requests) == 4
        delayed = model.requests[3]
        assert "probe: available" in str(delayed.messages)
        assert "probe" not in delayed.callable_tools and "echo" in delayed.callable_tools
        assert set(delayed.callable_tools) <= {spec.name for spec in delayed.tools}
        model.turns.append(tool_turn(""))
        other = await rt.agent.receive(inbound(rt, scene="public_group", mention=True))
        await delivered(rt, other, "fictional reply")
        fresh = model.requests[4]
        assert "probe" not in fresh.callable_tools and "probe: disabled" in str(fresh.messages)
        assert tool_message(model.requests[-1]) == "sample"
        assert rt.host.runtimes[rt.cid, "echo-tool"].plugin is echo
        await settled(rt)


@pytest.mark.parametrize("mode", ["cancel", "wait", "escalate"])
async def test_shutdown_before_claim(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"probe-tool"}))
    async with ready_runtime(tmp_path, home_factory=probe_home) as rt:
        phase = "key" if mode == "cancel" else "prepare"
        script(rt, request("wait" if mode == "wait" else phase))
        directory = rt.home / "plugins/probe-tool"
        worker = rt.host.runtimes[rt.cid, "probe-tool"].plugin
        trace = await rt.agent.receive(inbound(rt))
        finalization = rt.kernel.finalizations[trace]
        await wait_for(lambda: (directory / phase).exists())
        drain = rt.agent.drain
        entered = asyncio.Event()

        async def draining():
            entered.set()
            await drain()

        monkeypatch.setattr(rt.agent, "drain", draining)
        closing = asyncio.create_task(rt.stop("cancel" if mode == "cancel" else "wait"))
        try:
            if mode != "cancel":
                await wait_for(entered.is_set)
                assert worker.busy and not closing.done() and not rt.kernel.tokens[trace].cancelled
        finally:
            if mode == "wait":
                (directory / "release").touch()
            elif mode == "escalate":
                rt.escalated.set()
            await wait_for(closing.done)
            await asyncio.gather(closing, return_exceptions=True)
        assert closing.result()["state"] == "stopped"
        assert rt.clock.monotonic() == 0
        assert finalization.released and not finalization.failed
        assert rt.storage_owner.status()["finalizers"] == 0
        assert not rt.kernel.task_slots.running and not rt.kernel.task_slots.pending
        await check_exit(worker)
        ledger = Ledger(rt.kernel.ledger.path, rt.cid, rt.clock, readonly=True)
        try:
            record = ledger.get("record", trace)
            if mode == "wait":
                assert record["exec_status"] == "ok" and record["delivery_status"] == "sent"
                assert (directory / "execute").exists()
            else:
                assert record["exec_status"] == "cancelled" and not record["task_id"]
                assert not ledger.rows("invocation") and not ledger.intents(trace)
                assert not (directory / "execute").exists()
        finally:
            ledger.close()
