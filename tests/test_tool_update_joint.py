"""Switch a queued tool through real reply, worker, ledger and receipt boundaries."""

import asyncio
import json
from collections import namedtuple
from contextlib import asynccontextmanager, closing
from datetime import timedelta

import pytest

from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.ledger import Ledger
from clytie.plugin_host.processes import ManagedProcess
from clytie.sdk.types import DeliverySplit, ModelTurn

from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_isolated_calls import invoke_worker
from .test_isolated_tools import delivered, script, settled, tool_message, wait_for
from .test_kernel_service import new_record, reply
from .test_storage_agent_lifecycle import inbound, ready_runtime
from .test_storage_kernel import owned_kernel
from .test_task_ack import tool_turn
from .tool_update_helpers import (
    PACKAGE,
    TOOL,
    lifecycle,
    recorded,
    running,
    runtime_home,
    select,
    stage,
    turn,
)

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")

MAINTENANCE = "这个能力暂时维护中"
OPERATIONS = ["idempotency_key", "prepare", "execute"]
WorkerCall = namedtuple("WorkerCall", "process generation tool op call_id trace task_id")


def observe_calls(monkeypatch):
    calls = []
    write = ManagedProcess.write

    async def observe(process, data):
        await write(process, data)
        (generation, _, op, call_id), kind, payload = json.loads(data)
        if kind == "call" and call_id is not None:
            tool, _, context = payload
            calls.append(
                WorkerCall(
                    process, generation, tool, op, call_id, context["trace_id"], context["task_id"]
                )
            )

    monkeypatch.setattr(ManagedProcess, "write", observe)
    return calls


async def begin_update(host, cid):
    stage(host.home / "plugins" / PACKAGE)
    update = asyncio.create_task(host.update_tool(cid, PACKAGE))
    await wait_for(lambda: update.done() or host.tool_maintenance(cid, PACKAGE))
    if update.done():
        pytest.fail(f"Update did not wait for accepted work: {await update!r}")
    return update


@asynccontextmanager
async def occupied_slots(rt, model):
    """Two ordinary echo tasks hold their slots in their follow-up model turns."""
    holds = {}

    async def hold(req, cancel):
        gate = holds[req.trace_id] = asyncio.Event()
        await gate.wait()
        return ModelTurn(text="echo done", finish="stop", usage={})

    async def finish_next():
        trace = next(iter(holds))
        holds.pop(trace).set()
        await delivered(rt, trace, "echo done")

    try:
        for _ in range(2):
            model.turns.extend([tool_turn(""), hold])
            trace = await rt.agent.receive(inbound(rt))
            await wait_for(lambda: trace in holds)
        assert rt.kernel.task_slots.running == set(holds)
        yield finish_next
    finally:
        for gate in holds.values():
            gate.set()


async def queue_sample(rt, model, text):
    model.turns.append(turn(text))
    incoming = inbound(rt)
    trace = await rt.agent.receive(incoming)
    await wait_for(lambda: trace in rt.kernel.task_slots.pending)
    assert "owner_private" not in rt.kernel.queue.running
    ledger = rt.kernel.ledger
    record = await run_sync(ledger, ledger.get, "record", trace)
    assert record["task_id"] and record["deadline"] is None
    (claim,) = [
        c for c in await run_sync(ledger, ledger.rows, "invocation") if c["trace_id"] == trace
    ]
    assert claim["status"] == "pending" and claim["started_at"] is None
    assert json.loads(claim["idem_key"]) == [
        rt.cid,
        PACKAGE,
        TOOL,
        incoming.event_id,
        f"{trace}:sample_call",
    ]
    return trace, record


def observe_handoff(monkeypatch, old, owner, trace, channel, receipt):
    """Hold the real reply receipt and record the order of ownership changes."""
    send = channel.send
    wait = old.child.wait
    start = ManagedProcess.start_worker
    order = []
    sending = asyncio.Event()

    async def hold_receipt(intent, cancel):
        value = await send(intent, cancel)
        if intent.trace_id == trace and intent.kind == "reply":
            sending.set()
            await receipt.wait()
        return value

    async def real_wait():
        result = await wait()
        order.append(("wait", result))
        return result

    async def launch(*args, **kwargs):
        order.append(("launch", old.process._exited.is_set() and old.exited_cleanly))
        return await start(*args, **kwargs)

    monkeypatch.setattr(channel, "send", hold_receipt)
    monkeypatch.setattr(old.child, "wait", real_wait)
    monkeypatch.setattr(ManagedProcess, "start_worker", staticmethod(launch))
    owner.on_complete(lambda: order.append(("settled", owner.token.released)))
    return order, sending


async def check_progress(rt, model, trace, old, update, finish_next):
    host, kernel, agent = rt.host, rt.kernel, rt.agent
    cid, ledger = rt.cid, kernel.ledger
    assert host.is_active(cid, PACKAGE)
    model.turns.append(turn("closed"))
    closed = await agent.receive(inbound(rt))
    task = await delivered(rt, closed, "fictional reply")
    assert task["kind"] == "chat" and not task["content"]["invocations"]
    paused, denial = model.requests[-2:]
    assert TOOL not in paused.callable_tools and MAINTENANCE in str(paused.messages)
    assert tool_message(denial) == MAINTENANCE
    assert trace in kernel.task_slots.pending and not update.done()

    await rt.clock.advance_and_drain(12)
    now = rt.clock.now()
    await finish_next()
    await wait_for(lambda: old.wake in old.serving or update.done())
    assert old.busy and old.identity[2:] == ["execute", "sample_call"]
    active = await run_sync(ledger, ledger.get, "record", trace)
    assert active["slot_acquired_at"] == now.isoformat()
    assert (
        active["deadline"] == (now + timedelta(seconds=active["task_timeout_seconds"])).isoformat()
    )
    await finish_next()
    chat = await agent.receive(inbound(rt))
    assert (await delivered(rt, chat, "fictional reply"))["kind"] == "chat"
    model.turns.append(tool_turn(""))
    control = await agent.receive(inbound(rt))
    task = await delivered(rt, control, "fictional reply")
    assert task["tool"] == "echo" and tool_message(model.requests[-1]) == "sample"
    assert old.wake in old.serving and rt.clock.now() == now and not update.done()
    assert kernel.task_slots.running == {trace}


async def test_queued_switch_receipts_exit_and_independent_replies(tmp_path, monkeypatch):
    select(monkeypatch)
    calls = observe_calls(monkeypatch)
    async with ready_runtime(tmp_path, home_factory=runtime_home) as rt:
        host, kernel, agent = rt.host, rt.kernel, rt.agent
        cid, ledger = rt.cid, kernel.ledger
        old = host.runtimes[cid, PACKAGE].plugin
        echo = host.runtimes[cid, "echo-tool"].plugin
        channel = next(iter(rt.channels.values()))
        model = script(rt)
        before = recorded(host)
        assert before[PACKAGE]["plugin_version"] == "1.0.0"
        assert host.settings[cid]["plugins"][PACKAGE]["enabled"]
        expected = {}

        async def exercise(worker, version):
            for text in ("one", "two"):
                model.turns.append(turn(text))
                trace = await agent.receive(inbound(rt))
                task = await delivered(rt, trace, "fictional reply")
                request, result = model.requests[-2:]
                assert TOOL in request.callable_tools and "sample: available" in str(
                    request.messages
                )
                assert tool_message(result) == f"{version}:{text}"
                expected[trace] = (worker, task["task_id"], tool_message(result))

        await exercise(old, "1.0.0")
        received, resume = asyncio.Event(), asyncio.Event()
        receipt = asyncio.Event()
        update = None

        async def delayed(req, cancel):
            received.set()
            await resume.wait()
            return ModelTurn(**turn("obsolete", "old_call"), usage={"input_tokens": 17})

        model.turns.append(delayed)
        stale = await agent.receive(inbound(rt, scene="public_group", mention=True))
        try:
            await wait_for(received.is_set)
            original = model.requests[-1]
            assert original.trace_id == stale and TOOL in original.callable_tools
            async with occupied_slots(rt, model) as finish_next:
                trace, queued = await queue_sample(rt, model, "wait")
                owner = kernel.finalizations[trace]
                assert not old.busy
                order, sending = observe_handoff(monkeypatch, old, owner, trace, channel, receipt)
                update = await begin_update(host, cid)
                await check_progress(rt, model, trace, old, update, finish_next)

                await rt.clock.advance_and_drain(1)
                await wait_for(lambda: sending.is_set() or update.done())
                assert sending.is_set() and not old.busy and not order
                assert not update.done() and host.is_active(cid, PACKAGE)
                assert not owner.released and recorded(host) == before
                receipt.set()
                task = await delivered(rt, trace, "fictional reply")
                assert task["task_id"] == queued["task_id"]
                expected[trace] = (old, task["task_id"], "1.0.0:wait")
                await wait_for(update.done)
                result = await update
                assert result.outcome == "published" and result.available and not result.pending
                assert order == [("settled", True), ("wait", 0), ("launch", True)]
            new = host.runtimes[cid, PACKAGE].plugin
            assert new.run != old.run and new.process is not old.process
            assert host.settings[cid]["plugins"][PACKAGE]["enabled"]
            assert host.runtimes[cid, "echo-tool"].plugin is echo and not echo.withdrawn.cancelled
            assert rt.agent is agent and rt.kernel is kernel
            assert lifecycle(host) == [
                "plugin.enabled",
                "plugin.disabled",
                "plugin.updated",
                "plugin.enabled",
            ]
            resume.set()
            task = await delivered(rt, stale, "fictional reply")
            assert not task["content"]["invocations"] and task["model_calls"] == 2
            follow = model.requests[-1]
            assert follow.trace_id == stale and TOOL not in follow.callable_tools
            assert tool_message(follow) == MAINTENANCE
            assert follow.messages[: len(original.messages)] == original.messages
            await exercise(new, "2.0.0")
            await settled(rt)
        finally:
            resume.set()
            receipt.set()
            if update and not update.done():
                update.cancel()
                await asyncio.gather(update, return_exceptions=True)

    assert rt.storage_owner.status()["finalizers"] == 0
    assert all(not w.unsettled and not w.callbacks for w in (old, echo, new))
    assert recorded(host) == {
        **before,
        PACKAGE: {"plugin_version": "2.0.0", "data_version": 1},
    }
    with closing(Ledger(ledger.path, cid, rt.clock, readonly=True)) as disk:
        claims = [row for row in disk.rows("invocation") if row["tool"] == TOOL]
        assert [row["trace_id"] for row in claims] == list(expected)
        assert [row["result"]["content"] for row in claims] == [v[2] for v in expected.values()]
        usages = [
            r
            for r in disk.rows("audit")
            if r.get("trace_id") == stale and r["kind"] == "model.usage"
        ]
        assert usages[0]["input_tokens"] == 17
        attempts = disk.rows("attempt")
        assert len(attempts) == len(channel.sent)
        for sent in channel.sent:
            (attempt,) = [a for a in attempts if a["intent_id"] == sent.intent_id]
            assert attempt["status"] == "sent" and attempt["receipt"]["intent_id"] == sent.intent_id
        target = [call for call in calls if call.tool == TOOL]
        assert len(target) == 3 * len(expected)
        for trace, (worker, task_id, _) in expected.items():
            actual = [call for call in target if call.trace == trace]
            assert [call.op for call in actual] == OPERATIONS
            assert all(
                call.process is worker.process
                and call.generation == worker.run
                and call.call_id == "sample_call"
                for call in actual
            )
            assert actual[-1].task_id == disk.get("record", trace)["task_id"] == task_id
        assert [c.op for c in calls if c.process is echo.process] == OPERATIONS * 3


@pytest.mark.parametrize("stop", ["cancel_task", "expire_update"])
async def test_queued_switch_preserves_task_ownership(tmp_path, monkeypatch, stop):
    select(monkeypatch)
    calls = observe_calls(monkeypatch)
    async with ready_runtime(tmp_path, home_factory=runtime_home) as rt:
        model = script(rt)
        kernel = rt.kernel
        old = rt.host.runtimes[rt.cid, PACKAGE].plugin
        async with occupied_slots(rt, model) as finish_next:
            trace, queued = await queue_sample(rt, model, "ordinary")
            owner = kernel.finalizations[trace]
            update = await begin_update(rt.host, rt.cid)
            try:
                if stop == "cancel_task":
                    assert (
                        await kernel.cancel(
                            rt.cid, inbound(rt).message.sender, "owner_private", queued["task_id"]
                        )
                        == "cancelled"
                    )
                    await wait_for(update.done)
                    assert (await update).outcome == "published"
                    assert owner.released and old.exited_cleanly
                    assert not any(
                        i.trace_id == trace and i.kind == "reply"
                        for i in next(iter(rt.channels.values())).sent
                    )
                else:
                    await rt.clock.advance_and_drain(30)
                    await wait_for(update.done)
                    result = await update
                    assert (result.outcome, result.write, result.available) == (
                        "timed_out",
                        "none",
                        True,
                    )
                    assert rt.host.runtimes[rt.cid, PACKAGE].plugin is old
                    assert trace in kernel.task_slots.pending and not kernel.tokens[trace].cancelled
                    assert not owner.released and not owner.token.released
                await finish_next()
                if stop == "expire_update":
                    await delivered(rt, trace, "fictional reply")
                    assert tool_message(model.requests[-1]) == "1.0.0:ordinary"
                await finish_next()
                await settled(rt)
            finally:
                if not update.done():
                    update.cancel()
                    await asyncio.gather(update, return_exceptions=True)
    assert rt.storage_owner.status()["finalizers"] == 0
    assert recorded(rt.host)[PACKAGE]["plugin_version"] == (
        "2.0.0" if stop == "cancel_task" else "1.0.0"
    )
    with closing(Ledger(kernel.ledger.path, rt.cid, rt.clock, readonly=True)) as disk:
        (claim,) = [i for i in disk.rows("invocation") if i["trace_id"] == trace]
        record = disk.get("record", trace)
        assert record["task_id"] == queued["task_id"]
        ops = [c.op for c in calls if c.process is old.process]
        if stop == "cancel_task":
            assert record["exec_status"] == claim["status"] == "cancelled"
            assert record["deadline"] is None and claim["started_at"] is None
            assert ops == OPERATIONS[:2]
        else:
            assert record["exec_status"] == claim["status"] == "ok"
            assert record["slot_acquired_at"] == claim["started_at"]
            assert ops == OPERATIONS


@pytest.mark.parametrize("mode", ["wait", "cancel", "escalate"])
async def test_companion_shutdown_withdraws_draining_update(tmp_path, monkeypatch, mode):
    select(monkeypatch)
    async with ready_runtime(tmp_path, home_factory=runtime_home) as rt:
        kernel, host, cid = rt.kernel, rt.host, rt.cid
        old = host.runtimes[cid, PACKAGE].plugin
        model = script(rt, turn("long" if mode == "escalate" else "wait"))
        trace = await rt.agent.receive(inbound(rt))
        await wait_for(lambda: old.wake in old.serving and old.identity[2] == "execute")
        await kernel.reactions.drain()
        token, owner = kernel.tokens[trace], kernel.finalizations[trace]
        record = await owner.read(kernel.ledger.get, "record", trace)
        update = await begin_update(host, cid)
        release = asyncio.Event()
        write = old.process.write

        async def hold_deadline(data):
            # Allow escalation to reach the same task after its deadline was committed.
            if json.loads(data)[1] == "cancel":
                await release.wait()
            await write(data)

        if mode == "escalate":
            monkeypatch.setattr(old.process, "write", hold_deadline)
        shutdown = asyncio.create_task(rt.stop("cancel" if mode == "cancel" else "wait"))
        try:
            await wait_for(update.done)
            result = await update
            assert (result.outcome, result.write) == ("abandoned", "none")
            if mode != "cancel":
                await wait_for(lambda: kernel.reactions.stopping)
                assert old.ready and not token.cancelled and not shutdown.done()
                assert not result.available
                if mode == "wait":
                    await rt.clock.advance_and_drain(1)
                else:
                    await rt.clock.advance_and_drain(record["task_timeout_seconds"])
                    await wait_for(lambda: token.cancelled)
                    assert token.reason == "deadline"
                    rt.escalated.set()
                    await wait_for(lambda: kernel.task_slots.stopping)
        except BaseException:
            rt.escalated.set()
            raise
        finally:
            release.set()
            await wait_for(shutdown.done)
        assert (await shutdown)["state"] == "stopped"
        assert old.exited_cleanly and owner.token.released and not host._accepted_tools
        assert not kernel.task_slots.running and not kernel.task_slots.pending
        assert rt.storage_owner.status()["finalizers"] == 0
        assert "plugin.updated" not in lifecycle(host)
    assert recorded(host)[PACKAGE]["plugin_version"] == "1.0.0"
    with closing(Ledger(kernel.ledger.path, cid, rt.clock, readonly=True)) as disk:
        (claim,) = disk.rows("invocation")
        record = disk.get("record", trace)
        assert claim["trace_id"] == trace and claim["status"] == record["exec_status"]
        if mode == "wait":
            assert record["exec_status"] == "ok" and record["delivery_status"] == "sent"
            assert tool_message(model.requests[-1]) == "1.0.0:wait"
            assert TOOL not in model.requests[-1].callable_tools
        else:
            assert record["exec_status"] == "cancelled" and len(model.requests) == 1
            cause = "cancelled" if mode == "cancel" else "deadline"
            assert token.reason == claim["error"]["code"] == cause
            assert all(i["status_reaction"] for i in disk.intents(trace))


@asynccontextmanager
async def pending_reply(tmp_path, monkeypatch, *, split=False):
    """Keep the original invocation and delivery under the same reservation."""
    async with owned_kernel(tmp_path) as (kernel, channel):
        kernel.reactions.enabled = False
        async with running(tmp_path, monkeypatch, clock=kernel.clock) as (host, old, _):
            _, inv, _ = await new_record(kernel)
            (reg,) = host.registrations(inv.companion_id, "tool")
            owner = OwnedFinalization(kernel.delivery)
            try:
                result = await invoke_worker(kernel, host, reg, inv, "ok", finalization=owner)
                assert result.content == "1.0.0:ok"
                record = await owner.read(kernel.ledger.get, "record", inv.trace_id)
                if split:
                    intents = [
                        reply(record).model_copy(
                            update={"split": DeliverySplit(group_id="example", index=n, total=2)}
                        )
                        for n in range(2)
                    ]
                else:
                    intents = [reply(record)]
                await kernel.seal(inv.trace_id, "ok", intents)
                yield kernel, channel, host, old, owner, intents
            finally:
                if owner.leases:
                    owner.release()


@pytest.mark.parametrize("late", [True, False], ids=["late", "mismatched"])
async def test_unknown_group_and_late_receipt_during_switch(tmp_path, monkeypatch, late):
    async with pending_reply(tmp_path, monkeypatch, split=True) as state:
        kernel, channel, host, old, owner, (first, rest) = state
        ledger, clock = kernel.ledger, kernel.clock
        entered, resume = asyncio.Event(), asyncio.Event()
        send = channel.send
        receipts = []

        async def paused(intent, cancel):
            actual = await send(intent, cancel)
            entered.set()
            await resume.wait()
            value = actual if late else actual.model_copy(update={"intent_id": rest.intent_id})
            receipts.append(value)
            return value

        channel.send = paused
        releases = []
        owner.on_complete(lambda: releases.append(owner.token.released))
        sending = asyncio.create_task(kernel.delivery.deliver(first.trace_id, finalization=owner))
        update = None
        try:
            await wait_for(entered.is_set)
            if late:
                # Start the switch during the existing delivery grace period.
                await clock.advance_and_drain(kernel.delivery.group_max)
                assert kernel.delivery.active_tokens[first.intent_id].cancelled
            update = await begin_update(host, first.companion_id)
            if late:
                await clock.advance_and_drain(kernel.delivery.grace)
            else:
                resume.set()
            await wait_for(sending.done)
            assert await sending == {first.intent_id: "unknown"}
            owner.release()
            if late:
                assert not update.done() and not releases and not owner.token.released
                assert old.ready and ledger._owner.status()["finalizers"] == 1
            assert await kernel.delivery.send_one(first.intent_id) == "unknown"
            resume.set()
            await wait_for(update.done)
            assert (await update).outcome == "published" and old.exited_cleanly
            assert releases == [True] and ledger._owner.status()["finalizers"] == 0
            assert [s.intent_id for s in channel.text] == [first.intent_id]
            (receipt,) = receipts
            if late:
                # An identical callback after publication must not change the original fact.
                assert not await run_sync(
                    ledger, ledger.record_receipt, first.intent_id, 1, receipt
                )
        finally:
            resume.set()
            if update and not update.done():
                update.cancel()
            await asyncio.gather(*(job for job in (sending, update) if job), return_exceptions=True)
    assert recorded(host)[PACKAGE]["plugin_version"] == "2.0.0"
    with closing(
        Ledger(tmp_path / "ledger.sqlite3", first.companion_id, clock, readonly=True)
    ) as disk:
        (claim,) = disk.rows("invocation")
        assert claim["trace_id"] == first.trace_id and claim["result"]["content"] == "1.0.0:ok"
        (attempt,) = disk.rows("attempt")
        assert attempt["intent_id"] == first.intent_id and attempt["n"] == 1
        assert attempt["receipt"] == (receipt.model_dump(mode="json") if late else None)
        assert attempt["status"] == ("sent" if late else "unknown")
        record = disk.get("record", first.trace_id)
        assert record["delivery_status"] == ("partial" if late else "unknown")
        primary, skipped = disk.intents(first.trace_id)
        assert primary["split"]["group_id"] == skipped["split"]["group_id"] == "example"
        assert skipped["intent_id"] == rest.intent_id and not skipped["attempts"]
        assert skipped["error"]["code"] == "skipped_after_unknown"
        kinds = [row["kind"] for row in disk.rows("audit")]
        assert kinds.count("late_receipt") == int(late)
        assert kinds.count("mismatched_receipt") == int(not late)


async def test_failed_receipt_write_outlives_update_timeout(tmp_path, monkeypatch):
    async with pending_reply(tmp_path, monkeypatch) as state:
        kernel, channel, host, old, owner, (intent,) = state
        ledger = kernel.ledger
        receipts = []
        record_receipt = Ledger.record_receipt

        def fail_once(store, intent_id, n, receipt, **kwargs):
            if not receipts:
                receipts.append((intent_id, n, receipt))
                raise OSError("fictional receipt commit failure")
            return record_receipt(store, intent_id, n, receipt, **kwargs)

        monkeypatch.setattr(Ledger, "record_receipt", fail_once)
        update = await begin_update(host, intent.companion_id)
        try:
            with pytest.raises(OSError, match="fictional receipt commit failure"):
                await kernel.delivery.deliver(intent.trace_id, finalization=owner)
            owner.release()
            await kernel.clock.advance_and_drain(30)
            await wait_for(update.done)
            assert (await update).outcome == "timed_out" and old.ready
            assert owner.failed and not owner.token.released
            assert ledger._owner.status()["finalizers"] == 1
            (attempt,) = await run_sync(ledger, ledger.rows, "attempt")
            assert attempt["status"] == "sending" and attempt["receipt"] is None
            assert attempt["intent_id"] == intent.intent_id and len(channel.text) == 1
            assert intent.trace_id in kernel.task_slots.running
        finally:
            if not update.done():
                update.cancel()
                await asyncio.gather(update, return_exceptions=True)
            if owner.failed and receipts:
                # Test-only repair of the injected fault, using the actual saved receipt.
                assert await owner.persist(ledger.record_receipt, *receipts[0])
                await kernel.complete(intent.trace_id)
                owner.failed = False
                owner.release()
        assert owner.token.released and not kernel.task_slots.running
    assert recorded(host)[PACKAGE]["plugin_version"] == "1.0.0"
    with closing(
        Ledger(tmp_path / "ledger.sqlite3", intent.companion_id, kernel.clock, readonly=True)
    ) as disk:
        (attempt,) = disk.rows("attempt")
        assert attempt["intent_id"] == intent.intent_id and attempt["status"] == "sent"
        assert attempt["receipt"] == receipts[0][2].model_dump(mode="json")
