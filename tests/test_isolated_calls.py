"""跨进程工具的调用归属、委托排队和协作取消。"""

import asyncio
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import timedelta

import pytest

from clytie.agent.service import Capability
from clytie.backup.coordination import run_sync
from clytie.kernel import service
from clytie.kernel.ledger import Ledger
from clytie.plugin_host import PluginHost
from clytie.sdk.types import ToolCall

from .host_helpers import enable, host
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_isolated_tools import (
    check_exit,
    install_probe,
    observe_echo,
    request,
    select,
    tool_message,
    wait_for,
)
from .test_kernel_service import Capability as LocalTool
from .test_kernel_service import accepted_task, new_record, setup
from .test_storage_kernel import owned_kernel


async def test_echo_checks_access_before_key_and_skips_duplicate_work(tmp_path, monkeypatch):
    select(monkeypatch)
    kernel, _, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    h = host(tmp_path, clock=clock)
    try:
        runtime = await enable(h, "echo-tool")
        replies = observe_echo(runtime.plugin, monkeypatch)
        (registration,) = h.registrations("companion_a", "tool")
        call = ToolCall(call_id="same", tool="echo", arguments={"text": "fictional"})

        async def run(inv, value=call):
            tool = Capability(h, inv.companion_id, registration)
            return await kernel.execute(inv.trace_id, registration.plugin_id, value, tool, inv)

        _, first, source = await new_record(kernel)
        for gate, reason in (("permissions", "permission"), ("quota", "quota")):
            with monkeypatch.context() as patch:
                patch.setattr(kernel, gate, lambda *_: False)
                assert (await run(first)).reason_code == reason
        assert not replies
        invalid = call.model_copy(update={"arguments": {}})
        assert (await run(first, invalid)).reason_code == "invalid_arguments"
        assert not kernel.ledger.rows("invocation")
        assert replies == ["idempotency_key", "prepare"]
        replies.clear()
        result = await run(first)
        assert result.status == "ok" and result.content == "fictional"
        assert (await run(first))["result"] == result.model_dump(mode="json")
        _, second, other = await new_record(kernel, name="other")
        # 首份计划尚未交给账本时，让同键竞争者先完成领取和执行。
        ready, release = asyncio.Event(), asyncio.Event()
        prepare = registration.implementation.prepare

        async def defer_first(*args):
            plan = await prepare(*args)
            if not ready.is_set():
                ready.set()
                await release.wait()
            return plan

        monkeypatch.setattr(registration.implementation, "prepare", defer_first)
        deferred = asyncio.create_task(run(second))
        try:
            await wait_for(ready.is_set)
            winner = await run(second)
            assert winner.status == "ok"
        finally:
            release.set()
        assert (await deferred)["result"] == winner.model_dump(mode="json")
        normal = ["idempotency_key", "prepare", "execute"]
        assert replies == normal + ["idempotency_key"] + normal[:2] + normal
        rows = kernel.ledger.rows("invocation")
        assert [(r["trace_id"], json.loads(r["idem_key"])[3], r["status"]) for r in rows] == [
            (first.trace_id, source.event_id, "ok"),
            (second.trace_id, other.event_id, "ok"),
        ]
    finally:
        await h.close()
        await kernel.bus.drain()
        kernel.ledger.close()


async def test_probe_counts_match_claims_after_permission_denial_and_key_hit(tmp_path, monkeypatch):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    kernel, _, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    h = host(tmp_path, clock=clock)
    try:
        worker = (await enable(h, "probe-tool")).plugin
        (reg,) = h.registrations("companion_a", "tool")
        _, inv, _ = await new_record(kernel)
        call = ToolCall(call_id="same", tool=reg.key, arguments={"text": "sample"})

        async def run():
            tool = Capability(h, inv.companion_id, reg)
            return await kernel.execute(inv.trace_id, reg.plugin_id, call, tool, inv)

        def check_worker(keys, prepares, executions):
            for stage, count in (("key", keys), ("prepare", prepares), ("execute", executions)):
                marker = directory / stage
                lines = marker.read_text(encoding="ascii").splitlines() if marker.exists() else []
                assert lines == [str(worker.pid)] * count, stage

        with monkeypatch.context() as patch:
            patch.setattr(kernel, "permissions", lambda *_: False)
            assert (await run()).reason_code == "permission"
        check_worker(0, 0, 0)
        assert not kernel.ledger.rows("invocation")
        result = await run()
        assert result.status == "ok" and result.content == "sample"
        check_worker(1, 1, 1)
        (claimed,) = kernel.ledger.rows("invocation")
        assert claimed["trace_id"] == inv.trace_id and claimed["call_id"] == call.call_id
        assert (await run())["result"] == claimed["result"] == result.model_dump(mode="json")
        check_worker(2, 1, 1)
        assert kernel.ledger.rows("invocation") == [claimed]
    finally:
        await h.close()
        await kernel.bus.drain()
        kernel.ledger.close()


async def test_queued_echo_releases_chat_and_worker_until_slot(tmp_path, monkeypatch):
    select(monkeypatch)
    agent, _, _ = await make_agent(
        tmp_path,
        ECHO,
        ECHO,
        changes={"tasks": {"max_concurrent": 1, "default_deadline_seconds": 5}},
    )
    slots = agent.kernel.task_slots
    slots.request("occupied", None)
    try:
        worker = agent.host.runtimes[agent.cid, "echo-tool"].plugin
        replies = observe_echo(worker, monkeypatch)
        first = await agent.receive(event(agent))
        await wait_for(lambda: first in slots.pending)
        assert not worker.busy and "owner_private" not in agent.kernel.queue.running
        second = await agent.receive(event(agent))
        await wait_for(lambda: second in slots.pending)
        assert replies == ["idempotency_key", "prepare"] * 2
        await agent.clock.advance_and_drain(42)
        assert agent.ledger.get("record", first)["deadline"] is None
        target = agent.ledger.get("record", second)
        assert target["kind"] == "task" and target["deadline"] is None
        assert (
            await agent.kernel.cancel(
                agent.cid, event(agent).message.sender, "owner_private", target["task_id"]
            )
            == "cancelled"
        )
        slots.release("occupied")
        await agent.drain()
        assert not slots.pending and not slots.running
        assert replies.count("execute") == 1
        done, cancelled = agent.ledger.rows("invocation")
        now = agent.clock.now()
        assert (done["trace_id"], done["status"], done["started_at"]) == (
            first,
            "ok",
            now.isoformat(),
        )
        assert (
            agent.ledger.get("record", first)["deadline"]
            == (now + timedelta(seconds=5)).isoformat()
        )
        assert cancelled["trace_id"] == second and cancelled["status"] == "cancelled"
        assert cancelled["started_at"] is None
    finally:
        slots.release("occupied")
        await finish(agent)


async def test_prior_task_deadline_interrupts_next_key_without_claim(tmp_path, monkeypatch):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    kernel, _, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    h = host(tmp_path, clock=clock)
    try:
        worker = (await enable(h, "probe-tool")).plugin
        (reg,) = h.registrations("companion_a", "tool")
        _, inv, _ = await new_record(kernel)
        trace = inv.trace_id
        first = ToolCall(call_id="first", tool="local", arguments={})
        result = await kernel.execute(
            trace, "local-tool", first, LocalTool(clock), inv, timeout_s=6
        )
        assert result.status == "ok"
        previous = kernel.ledger.rows("invocation")
        assert [(i["call_id"], i["status"]) for i in previous] == [("first", "ok")]
        clock.advance(4)
        second = ToolCall(call_id="second", tool=reg.key, arguments={"text": "key"})
        tool = Capability(h, inv.companion_id, reg)
        pending = asyncio.create_task(kernel.execute(trace, reg.plugin_id, second, tool, inv))
        await wait_for((directory / "key").exists)
        # 另一个记录请求同包时不能排在卡住的取键之后。
        _, other, _ = await new_record(kernel, name="other")
        other_tool = Capability(h, other.companion_id, reg)
        busy = asyncio.create_task(
            kernel.execute(other.trace_id, reg.plugin_id, second, other_tool, other)
        )
        await wait_for(busy.done)
        refused = await busy
        assert refused.status == "error" and refused.error.code == "tool_busy"
        assert (
            refused.content.strip() and not kernel.ledger.get("record", other.trace_id)["cancelled"]
        )
        assert kernel.ledger.rows("invocation") == previous
        await clock.advance_and_drain(1)
        assert not pending.done() and worker.busy
        await clock.advance_and_drain(1)
        await wait_for(pending.done)
        result = await pending
        assert result.status == "cancelled" and result.error.code == "deadline"
        assert kernel.tokens[trace].reason == "deadline"
        assert kernel.ledger.rows("invocation") == previous
        assert not (directory / "prepare").exists()
        await check_exit(worker)
    finally:
        (directory / "release").touch()
        await h.close()
        await kernel.bus.drain()
        kernel.ledger.close()


@pytest.mark.parametrize(("mode", "reason"), [("cancel", "cancelled"), ("stuck", "deadline")])
async def test_executor_cancellation_keeps_first_reason(tmp_path, monkeypatch, mode, reason):
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"probe-tool"}))
    directory = install_probe(tmp_path)
    agent, channel, model = await make_agent(
        tmp_path, request(mode), changes={"tasks": {"default_deadline_seconds": 3}}
    )
    kernel, clock = agent.kernel, agent.clock
    try:
        worker = (await enable(agent.host, "probe-tool")).plugin
        agent.config["plugins"]["probe-tool"] = {"enabled": True}
        incoming = event(agent)
        trace = await agent.receive(incoming)
        await wait_for((directory / "execute").exists)
        token = kernel.tokens[trace]
        if mode == "cancel":
            cancellation = asyncio.create_task(
                kernel.cancel(agent.cid, incoming.message.sender, "owner_private")
            )
            await wait_for(cancellation.done)
            assert await cancellation == "cancelled"
            assert (directory / "cancelled").read_text(encoding="ascii") == reason
            assert worker.process.returncode is None and not worker.busy
        else:
            await clock.advance_and_drain(3)
            assert token.reason == "deadline"
            token.cancel("cancelled")
            await clock.advance_and_drain(kernel.grace - 1)
            assert worker.busy and worker.process.returncode is None
            await clock.advance_and_drain(1)
            await check_exit(worker)
        await agent.drain()
        (invocation,) = agent.ledger.rows("invocation")
        assert (
            invocation["status"] == "cancelled"
            and invocation["error"]["code"] == token.reason == reason
        )
        assert agent.ledger.get("record", trace)["exec_status"] == "cancelled"
        assert all(i["status_reaction"] for i in agent.ledger.intents(trace))
        assert channel.reacts[-1].emoji == kernel.reactions.emojis["failed"]
        assert not channel.sent and len(model.requests) == 1
        assert [e.name for e in kernel.events].count("task.failed") == 1
    finally:
        (directory / "release").touch()
        await clock.advance_and_drain(3 + kernel.grace)
        await finish(agent)


async def test_late_echo_is_only_audited_while_next_call_waits_on_host_clock(tmp_path, monkeypatch):
    select(monkeypatch)
    install_probe(tmp_path)
    async with owned_kernel(tmp_path) as (kernel, _):
        kernel.reactions.enabled = False
        clock, ledger = kernel.clock, kernel.ledger
        h = host(tmp_path, clock=clock)
        received, release, sleeping = asyncio.Event(), asyncio.Event(), asyncio.Event()
        try:
            await enable(h, "probe-tool")
            (reg,) = h.registrations("companion_a", "tool")
            sleep = clock.sleep

            async def signal_sleep(seconds):
                if seconds == 2:
                    sleeping.set()
                await sleep(seconds)

            monkeypatch.setattr(clock, "sleep", signal_sleep)

            async def run(text):
                _, inv, _ = await new_record(kernel, name=text)
                tool = Capability(h, inv.companion_id, reg)
                execute = tool.execute

                async def delayed(*args):
                    # 进程已交还合法结果，推迟它到达内核的时间。
                    result = await execute(*args)
                    received.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        await release.wait()
                    return result

                if text == "late":
                    tool.execute = delayed
                call = ToolCall(call_id="same", tool=reg.key, arguments={"text": text})
                return await kernel.execute(inv.trace_id, reg.plugin_id, call, tool, inv)

            first = asyncio.create_task(run("late"))
            await wait_for(received.is_set)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert ledger._owner.status()["finalizers"] == 1
            second = asyncio.create_task(run("sleep"))
            await wait_for(sleeping.is_set)
            assert ledger._owner.status()["finalizers"] == 2
            release.set()
            await wait_for(lambda: ledger._owner.status()["finalizers"] == 1)
            await clock.advance_and_drain(1)
            assert not second.done()
            await clock.advance_and_drain(1)
            await wait_for(second.done)
            assert (await second).content == "sleep"
            await wait_for(lambda: ledger._owner.status()["finalizers"] == 0)
            old, new = await run_sync(ledger, ledger.rows, "invocation")
            assert old["status"] == "cancelled" and new["status"] == "ok"
            audits = await run_sync(ledger, ledger.rows, "audit")
            (late,) = [row for row in audits if row["kind"] == "late_result"]
            assert late["trace_id"] == old["trace_id"] and late["content"]["content"] == "late"
        finally:
            release.set()
            await h.close()


async def test_cancelled_waiter_keeps_reservation_until_confirmed_exit(tmp_path, monkeypatch):
    select(monkeypatch)
    async with owned_kernel(tmp_path) as (kernel, _):
        h = host(tmp_path, clock=kernel.clock)
        worker = (await enable(h, "echo-tool")).plugin
        process = worker.process
        entered = asyncio.Event()
        reap = process.reap_worker

        async def blocked_write(message):
            entered.set()
            await asyncio.Event().wait()

        async def failed_kill(**kwargs):
            raise OSError("fictional failure")

        try:
            monkeypatch.setattr(process, "write", blocked_write)
            monkeypatch.setattr(process, "reap_worker", failed_kill)
            (reg,) = h.registrations("companion_a", "tool")
            _, inv, _ = await new_record(kernel)
            tool = Capability(h, inv.companion_id, reg)
            call = ToolCall(call_id="key", tool=reg.key, arguments={"text": "sample"})
            job = asyncio.create_task(kernel.execute(inv.trace_id, reg.plugin_id, call, tool, inv))
            await wait_for(entered.is_set)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            await wait_for(
                lambda: any(m == "plugin.worker_exit_pending" for _, m, _ in h.log.entries)
            )
            assert not h.is_active(inv.companion_id, reg.plugin_id)
            assert process.returncode is None and not worker.busy
            assert not kernel.tokens[inv.trace_id].cancelled and kernel.clock.monotonic() == 0
            assert not await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
            assert kernel.ledger._owner.status()["finalizers"] == 1
        finally:
            await reap()
            await h.close()
        await wait_for(lambda: kernel.ledger._owner.status()["finalizers"] == 0)


async def invoke_worker(kernel, h, reg, inv, text, **kwargs):
    tool = Capability(h, inv.companion_id, reg)
    call = ToolCall(call_id="same", tool=reg.key, arguments={"text": text})
    return await kernel.execute(inv.trace_id, reg.plugin_id, call, tool, inv, **kwargs)


def delay_cancel_notice(kernel, monkeypatch):
    committed, notify = asyncio.Event(), asyncio.Event()

    async def delay_notice(store, command, *args, **kwargs):
        result = await run_sync(store, command, *args, **kwargs)
        if command == kernel._cancel_target:
            committed.set()
            await notify.wait()
        return result

    monkeypatch.setattr(service, "run_sync", delay_notice)
    return committed, notify


@pytest.mark.parametrize(
    "order",
    ["cancel_only", "failure_first", "commit_first", "deadline_first", "notice_first", "in_owner"],
)
async def test_worker_failure_respects_committed_cancellation(tmp_path, monkeypatch, order):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    async with owned_kernel(tmp_path) as (kernel, channel):
        ledger = kernel.ledger
        h = host(tmp_path, clock=kernel.clock)
        task = cancel = None
        committed, notify = delay_cancel_notice(kernel, monkeypatch)
        paused, release = threading.Event(), threading.Event()
        try:
            worker = (await enable(h, "probe-tool")).plugin
            (reg,) = h.registrations("companion_a", "tool")
            _, inv, _ = await new_record(kernel)
            trace = inv.trace_id
            task = asyncio.create_task(invoke_worker(kernel, h, reg, inv, "stuck", timeout_s=10))
            await wait_for((directory / "execute").exists)
            token = kernel.tokens[trace]
            await kernel.clock.advance_and_drain(9.875)
            if order == "failure_first":
                worker.process._process.kill()
                await wait_for(task.done)
            if order == "deadline_first":
                await kernel.clock.advance_and_drain(0.125)
                await wait_for(lambda: token.cancelled)
                assert token.reason == "deadline"
            if order == "in_owner":
                transaction = Ledger.transaction

                @contextmanager
                def pause_after_commit(self):
                    with transaction(self):
                        yield
                    if not paused.is_set() and self.get("record", trace)["cancelled"]:
                        paused.set()
                        assert release.wait(PROCESS_WAIT_TIMEOUT)

                monkeypatch.setattr(Ledger, "transaction", pause_after_commit)
            cancel = asyncio.create_task(kernel.cancel(inv.companion_id, inv.actor, "test_group"))
            if order == "in_owner":
                await wait_for(paused.is_set)
                uri = (tmp_path / "ledger.sqlite3").as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    (data,) = db.execute("SELECT data FROM record WHERE id=?", (trace,)).fetchone()
                    assert json.loads(data)["cancelled"]
                assert not token.cancelled and not committed.is_set()
                await kernel.clock.advance_and_drain(0.125)
                release.set()
            await wait_for(committed.is_set)
            assert (await run_sync(ledger, ledger.get, "record", trace))["cancelled"]
            if order not in ("deadline_first", "in_owner"):
                assert not token.cancelled
            if order == "notice_first":
                notify.set()
                await wait_for(lambda: token.cancelled)
            if order in ("commit_first", "notice_first"):
                await kernel.clock.advance_and_drain(0.125)
            if order in ("commit_first", "notice_first", "in_owner"):
                await wait_for(lambda: token.cancelled)
                assert token.reason == "cancelled"
            if order != "failure_first":
                assert not task.done() and worker.process.returncode is None
                worker.process._process.kill()
            await wait_for(task.done)
            notify.set()
            assert await cancel == "cancelled"
            result = await task
            await check_exit(worker)
            await kernel.reactions.drain()
            await wait_for(lambda: ledger._owner.status()["finalizers"] == 0)
            (entry,) = await run_sync(ledger, ledger.rows, "invocation")
            reason = "deadline" if order == "deadline_first" else "cancelled"
            expected = (
                ("error", "tool_failed") if order == "failure_first" else ("cancelled", reason)
            )
            assert (entry["status"], entry["error"]["code"]) == expected
            assert (result.status, result.error.code) == expected
            assert token.reason == reason
            audits = [row["kind"] for row in await run_sync(ledger, ledger.rows, "audit")]
            assert audits.count("cancel_requested") == 1 and "late_result" not in audits
            assert all(i["status_reaction"] for i in await run_sync(ledger, ledger.intents, trace))
            assert not kernel.task_slots.running and not kernel.task_slots.pending
            record = await run_sync(ledger, ledger.get, "record", trace)
            assert record["exec_status"] == "cancelled"
            assert not channel.text and channel.calls[-1].emoji == kernel.reactions.emojis["failed"]
        finally:
            release.set()
            notify.set()
            (directory / "release").touch()
            await asyncio.gather(*(t for t in (task, cancel) if t), return_exceptions=True)
            await h.close()
    assert ledger._owner.status()["finalizers"] == 0


async def test_light_timeout_reaches_worker_and_keeps_task_and_key(tmp_path, monkeypatch):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    async with owned_kernel(tmp_path) as (kernel, _):
        ledger = kernel.ledger
        inv = await accepted_task(kernel)
        trace = inv.trace_id
        h = host(tmp_path, clock=kernel.clock)
        try:
            worker = (await enable(h, "probe-tool")).plugin
            (reg,) = h.registrations("companion_a", "tool")

            async def run():
                return await invoke_worker(kernel, h, reg, inv, "cancel", light=True, timeout_s=2)

            task = asyncio.create_task(run())
            await wait_for((directory / "execute").exists)
            await kernel.clock.advance_and_drain(2)
            await wait_for(task.done)
            result = await task
            assert (directory / "cancelled").read_text(encoding="ascii") == "deadline"
            assert result.status == "cancelled" and result.error.code == "deadline"
            assert "超时" in result.content and worker.process.returncode is None
            assert not kernel.tokens[trace].cancelled and kernel.task_slots.running == {trace}
            assert (await run())["result"] == result.model_dump(mode="json")
            assert (directory / "execute").read_text(encoding="ascii").splitlines() == [
                str(worker.pid)
            ]
            await kernel.seal(trace, "ok")
            assert not kernel.task_slots.running
        finally:
            await h.close()
        await check_exit(worker)
    assert ledger._owner.status()["finalizers"] == 0


async def test_next_tool_inherits_committed_cancel_before_deadline(tmp_path, monkeypatch):
    select(monkeypatch)
    directory = install_probe(tmp_path)
    async with owned_kernel(tmp_path) as (kernel, channel):
        ledger = kernel.ledger
        h = host(tmp_path, clock=kernel.clock)
        committed, notify = delay_cancel_notice(kernel, monkeypatch)
        cancel = None
        try:
            worker = (await enable(h, "probe-tool")).plugin
            (reg,) = h.registrations("companion_a", "tool")
            _, inv, _ = await new_record(kernel)
            trace = inv.trace_id
            call = ToolCall(call_id="first", tool="local", arguments={})
            result = await kernel.execute(
                trace, "local-tool", call, LocalTool(kernel.clock), inv, timeout_s=10
            )
            assert result.status == "ok"
            previous = await run_sync(ledger, ledger.rows, "invocation")
            await kernel.clock.advance_and_drain(9.875)
            cancel = asyncio.create_task(kernel.cancel(inv.companion_id, inv.actor, "test_group"))
            await wait_for(committed.is_set)
            await kernel.clock.advance_and_drain(0.125)
            token = kernel.tokens[trace]
            assert not token.cancelled
            result = await invoke_worker(kernel, h, reg, inv, "ok")
            assert result.status == result.error.code == token.reason == "cancelled"
            assert not (directory / "key").exists() and not (directory / "execute").exists()
            notify.set()
            assert await cancel == "cancelled"
            await kernel.reactions.drain()
            assert await run_sync(ledger, ledger.rows, "invocation") == previous
            assert all(i["status_reaction"] for i in await run_sync(ledger, ledger.intents, trace))
            assert (
                not channel.text and not kernel.task_slots.running and not kernel.task_slots.pending
            )
        finally:
            notify.set()
            if cancel:
                await asyncio.gather(cancel, return_exceptions=True)
            await h.close()
        await check_exit(worker)
    assert ledger._owner.status()["finalizers"] == 0


async def test_cancelling_at_decoded_reply_keeps_one_late_result(tmp_path, monkeypatch):
    select(monkeypatch)
    async with owned_kernel(tmp_path) as (kernel, _):
        kernel.reactions.enabled = False
        ledger = kernel.ledger
        h = host(tmp_path, clock=kernel.clock)
        try:
            worker = (await enable(h, "echo-tool")).plugin
            (reg,) = h.registrations("companion_a", "tool")
            decode = worker._decode

            async def run(text):
                _, inv, _ = await new_record(kernel, name=text)
                return await invoke_worker(kernel, h, reg, inv, text)

            def cancel_on_reply(op, *args):
                result = decode(op, *args)
                if op == "execute":
                    # 已经解码成功，外层等待恰在结果交还前取消。
                    first.cancel()
                return result

            during_audit = []
            audit = Ledger.audit

            def observe(self, kind, **kwargs):
                if kind == "late_result":
                    during_audit.append(ledger._owner.status()["finalizers"])
                return audit(self, kind, **kwargs)

            monkeypatch.setattr(Ledger, "audit", observe)
            with monkeypatch.context() as patch:
                patch.setattr(worker, "_decode", cancel_on_reply)
                first = asyncio.create_task(run("late"))
                await wait_for(first.done)
                with pytest.raises(asyncio.CancelledError):
                    await first
            await wait_for(lambda: ledger._owner.status()["finalizers"] == 0)
            (entry,) = await run_sync(ledger, ledger.rows, "invocation")
            assert entry["status"] == "cancelled"
            assert (await run("next")).content == "next"
            audits = await run_sync(ledger, ledger.rows, "audit")
            late = [a for a in audits if a["kind"] == "late_result"]
            assert [(a["trace_id"], a["content"]["content"]) for a in late] == [
                (entry["trace_id"], "late")
            ]
            assert during_audit == [1]
        finally:
            await h.close()


@pytest.mark.parametrize("elapsed", [9, 10])
async def test_busy_worker_does_not_extend_task_deadline(tmp_path, monkeypatch, elapsed):
    directory = install_probe(tmp_path)
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"probe-tool"}))
    agent, channel, model = await make_agent(
        tmp_path, ECHO, request(), changes={"tasks": {"default_deadline_seconds": 10}}
    )
    kernel = agent.kernel
    busy = None
    try:
        worker = (await enable(agent.host, "probe-tool")).plugin
        agent.config["plugins"]["probe-tool"] = {"enabled": True}
        reg = next(r for r in agent.host.registrations(agent.cid, "tool") if r.key == "probe")
        _, inv, _ = await new_record(kernel)
        busy = asyncio.create_task(
            invoke_worker(kernel, agent.host, reg, inv, "stuck", timeout_s=60)
        )
        await wait_for((directory / "execute").exists)
        execute = agent.execute

        async def schedule(trace, conversation, actor, call, *args, **kwargs):
            # 前一个工具已领取并开始计时，推进到第二次调用的边界。
            if call.tool == "probe":
                agent.clock.advance(elapsed)
            return await execute(trace, conversation, actor, call, *args, **kwargs)

        monkeypatch.setattr(agent, "execute", schedule)
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert worker.busy and not busy.done()
        (directory / "release").touch()
        await wait_for(busy.done)
        assert (await busy).status == "ok"
        await kernel.seal(inv.trace_id, "ok")
        record = agent.ledger.get("record", trace)
        intents = [i for i in agent.ledger.intents(trace) if not i["status_reaction"]]
        calls = agent.ledger.rows("invocation")
        assert [i["tool"] for i in calls if i["trace_id"] == trace] == ["echo"]
        if elapsed == 10:
            assert (record["exec_status"], len(model.requests), len(intents)) == ("cancelled", 2, 0)
            assert kernel.tokens[trace].reason == "deadline" and not channel.sent
        else:
            assert record["exec_status"] == "ok" and len(model.requests) == 3
            assert tool_message(model.requests[-1]) == "工具正在忙"
            assert len(intents) == len(channel.sent) == 1 and intents[0]["status"] == "sent"
    finally:
        (directory / "release").touch()
        if busy:
            await asyncio.gather(busy, return_exceptions=True)
        await finish(agent)
