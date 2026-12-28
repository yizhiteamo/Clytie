"""真实所有者上的必要收尾容量；仅虚构能力、平台与 SQLite。"""

import asyncio
import threading

import pytest

from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.ledger import Ledger
from clytie.sdk.types import Receipt, ToolCall, ToolResult
from clytie.storage.owner import StorageBusy

from .test_kernel_service import Capability, accepted_task, new_record, reply
from .test_storage_kernel import owned_kernel


async def spin(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.001)  # noqa: TID251 -- 等待真实所有者线程，不是产品时钟。

    await asyncio.wait_for(wait(), 5)  # noqa: TID251 -- 失败保护，不驱动产品截止时间。


async def test_reply_cancellation_is_scoped_to_active_execution(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, channel):
        ledger = kernel.ledger
        first = await accepted_task(kernel)
        _, second, _ = await new_record(kernel, name="other")
        await kernel.execute(
            second.trace_id,
            "local-tool",
            ToolCall(tool="local", call_id="next", arguments={}),
            Capability(kernel.clock),
            second,
        )
        active, sealed = OwnedFinalization(kernel.delivery), OwnedFinalization(kernel.delivery)
        current = kernel.bind_reply(first.trace_id, active)
        other = kernel.bind_reply(second.trace_id, sealed)
        try:
            row = await run_sync(ledger, ledger.get, "record", first.trace_id)
            target = (first.actor, row["conversation_id"], row["task_id"], None, None, row["scene"])
            await run_sync(ledger, kernel._cancel_target, *target)
            assert current() == "cancelled" and other() is None
            assert not kernel.tokens[first.trace_id].cancelled
            await kernel.seal(first.trace_id, "ok")
            assert (await run_sync(ledger, ledger.get, "record", first.trace_id))[
                "exec_status"
            ] == "cancelled"
            row = await run_sync(ledger, ledger.get, "record", second.trace_id)
            await kernel.seal(second.trace_id, "ok", [reply(row)])
            assert (
                await kernel.cancel(
                    "companion_a", second.actor, row["conversation_id"], task_id=row["task_id"]
                )
                == "cancelled"
            )
            assert other() is None and not channel.text
            assert (await run_sync(ledger, ledger.get, "record", second.trace_id))[
                "exec_status"
            ] == "ok"
        finally:
            active.release()
            sealed.release()
        assert not kernel._reply_cancellations


async def test_capacity_rejection_precedes_tool_prepare_and_platform_send(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, channel):
        record, invocation, _ = await new_record(kernel)
        kernel.reactions.enabled = False
        intent = reply(record)
        await run_sync(kernel.ledger, kernel.ledger.register_intents, record["trace_id"], [intent])
        owner = kernel.ledger._owner
        reservations = [owner.reserve_finalizer() for _ in range(owner.finalizer_capacity)]
        capability = Capability(kernel.clock)
        try:
            with pytest.raises(StorageBusy):
                await kernel.execute(
                    record["trace_id"],
                    "echo-tool",
                    ToolCall(call_id="call", tool="echo", arguments={}),
                    capability,
                    invocation,
                )
            assert capability.prepared == capability.executed == 0
            with pytest.raises(StorageBusy):
                await kernel.delivery.send_one(intent.intent_id)
            assert not channel.text
        finally:
            for reservation in reservations:
                owner.release_finalizer(
                    reservation, executor_finished=True, obligations_complete=True
                )


async def test_receipt_uses_reserved_capacity_with_all_ordinary_slots_full(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, channel):
        record, _, _ = await new_record(kernel)
        intent = reply(record)
        await kernel.seal(record["trace_id"], "ok", [intent])
        entered, returned = asyncio.Event(), asyncio.Event()

        async def send(value, cancel):
            entered.set()
            await returned.wait()
            return Receipt(intent_id=value.intent_id, status="sent", at=kernel.clock.now())

        channel.send = send
        sending = asyncio.create_task(kernel.delivery.send_one(intent.intent_id))
        await entered.wait()
        owner = kernel.ledger._owner
        blocked, release = threading.Event(), threading.Event()

        def hold(*_):
            blocked.set()
            assert release.wait(5)

        commands = [owner.submit(hold)]
        await spin(blocked.is_set)
        commands.extend(owner.submit(lambda *_: None) for _ in range(owner.ordinary_capacity - 1))
        returned.set()
        await spin(lambda: sending.done() or owner.status()["queued"] == owner.ordinary_capacity)
        release.set()
        await asyncio.gather(*(command.result() for command in commands))
        assert await sending == "sent"
        await spin(lambda: owner.status()["finalizers"] == 0)


async def test_caller_cancellation_retains_late_send_obligation(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, channel):
        record, _, _ = await new_record(kernel)
        intent = reply(record)
        await kernel.seal(record["trace_id"], "ok", [intent])
        entered, returned = asyncio.Event(), asyncio.Event()

        async def send(value, cancel):
            entered.set()
            await returned.wait()
            return Receipt(intent_id=value.intent_id, status="sent", at=kernel.clock.now())

        channel.send = send
        sending = asyncio.create_task(kernel.delivery.send_one(intent.intent_id))
        await entered.wait()
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
        assert kernel.ledger._owner.status()["finalizers"] == 1
        returned.set()
        await spin(lambda: kernel.ledger._owner.status()["finalizers"] == 0)
        row = await run_sync(kernel.ledger, kernel.ledger.get, "intent", intent.intent_id)
        assert row["status"] == "sent"


@pytest.mark.parametrize("flag", ["silenced", "session_ending"])
async def test_state_change_while_begin_attempt_is_queued_prevents_send(tmp_path, flag):
    async with owned_kernel(tmp_path) as (kernel, channel):
        record, _, _ = await new_record(kernel)
        intent = reply(record)
        await kernel.seal(record["trace_id"], "ok", [intent])
        reached, release = threading.Event(), threading.Event()
        original = kernel.delivery._begin_attempt

        def waiting(*args):
            reached.set()
            assert release.wait(5)
            return original(*args)

        kernel.delivery._begin_attempt = waiting
        sending = asyncio.create_task(kernel.delivery.send_one(intent.intent_id))
        await spin(reached.is_set)
        setattr(kernel.delivery, flag, True)
        release.set()
        assert await sending == "failed"
        assert not channel.text
        assert not await run_sync(kernel.ledger, kernel.ledger.rows, "attempt")


async def test_cancel_during_invocation_registration_finishes_without_executing(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, _):
        record, invocation, _ = await new_record(kernel)
        kernel.reactions.enabled = False
        reached, release = threading.Event(), threading.Event()

        def intercept(resources, _):
            original = resources.ledger.claim_invocation

            def claim(*args, **kwargs):
                result = original(*args, **kwargs)
                reached.set()
                assert release.wait(5)
                return result

            resources.ledger.claim_invocation = claim

        await kernel.ledger._owner.execute(intercept)
        capability = Capability(kernel.clock)
        execution = asyncio.create_task(
            kernel.execute(
                record["trace_id"],
                "echo-tool",
                ToolCall(call_id="call", tool="echo", arguments={}),
                capability,
                invocation,
            )
        )
        await spin(reached.is_set)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        assert kernel.ledger._owner.status()["finalizers"] == 1
        release.set()
        await spin(lambda: kernel.ledger._owner.status()["finalizers"] == 0)
        rows = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
        assert rows[0]["status"] == "cancelled"
        assert capability.executed == 0


@pytest.mark.parametrize("local_timeout,user_cancel", [(False, False), (True, False), (True, True)])
async def test_tool_ignoring_cancellation_retains_slot_through_late_audit(
    tmp_path, local_timeout, user_cancel
):
    async with owned_kernel(tmp_path) as (kernel, _):
        if local_timeout:
            invocation = await accepted_task(kernel)
        else:
            _, invocation, _ = await new_record(kernel)
        kernel.reactions.enabled = False
        entered, released = asyncio.Event(), asyncio.Event()
        cleaning = asyncio.Event()
        from clytie.storage.finalization import current_finalizer

        class Late(Capability):
            async def execute(self, plan, inv, cancel):
                assert current_finalizer(kernel.ledger._owner) is None
                self.child = cancel
                entered.set()
                try:
                    await released.wait()
                except asyncio.CancelledError:
                    cleaning.set()
                    await released.wait()
                return await super().execute(plan, inv, cancel)

        tool = Late(kernel.clock)
        execution = asyncio.create_task(
            kernel.execute(
                invocation.trace_id,
                "echo-tool",
                ToolCall(call_id="call", tool="echo", arguments={}),
                tool,
                invocation,
                light=local_timeout,
                timeout_s=2 if local_timeout else None,
            )
        )
        await entered.wait()
        request = None
        try:
            if local_timeout:
                if user_cancel:
                    executor = kernel.tasks[invocation.trace_id]
                    await kernel.clock.advance_and_drain(2)
                    await spin(lambda: tool.child.cancelled)
                    await kernel.clock.advance_and_drain(1)
                    request = asyncio.create_task(
                        kernel.cancel(invocation.companion_id, invocation.actor, "test_group")
                    )
                    await spin(lambda: kernel.clock.pending_sleep_count == 2)
                    await kernel.clock.advance_and_drain(kernel.grace - 2)
                else:
                    await kernel.clock.advance_and_drain(2 + kernel.grace - 1)
                assert not execution.done()
                await kernel.clock.advance_and_drain(1)
                await spin(execution.done)
                assert (await execution).error.code == "deadline"
                if user_cancel:
                    await spin(cleaning.is_set)
                    await kernel.clock.advance_and_drain(1)
                    await spin(request.done)
                    assert await request == "cancelled"
                    assert tool.child.reason == "deadline"
                    assert not executor.done() and not kernel.task_slots.running
                else:
                    assert not kernel.tokens[invocation.trace_id].cancelled
                    await kernel.seal(invocation.trace_id, "ok")
            else:
                execution.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await execution
            assert kernel.ledger._owner.status()["finalizers"] == 1
            rows = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
            assert len(rows) == (2 if local_timeout else 1)
            assert rows[-1]["status"] == "cancelled"
        finally:
            released.set()
            if request and not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        await spin(lambda: kernel.ledger._owner.status()["finalizers"] == 0)
        assert await run_sync(kernel.ledger, kernel.ledger.rows, "invocation") == rows
        audits = await run_sync(kernel.ledger, kernel.ledger.rows, "audit")
        assert len([item for item in audits if item["kind"] == "late_result"]) == 1


async def test_unknown_retains_slot_until_late_receipt_without_resend(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, channel):
        record, _, _ = await new_record(kernel)
        intent = reply(record)
        await kernel.seal(record["trace_id"], "ok", [intent])
        entered, released = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(value, cancel):
            from clytie.storage.finalization import current_finalizer

            assert current_finalizer(kernel.ledger._owner) is None
            calls.append(value)
            entered.set()
            await released.wait()
            return Receipt(intent_id=value.intent_id, status="sent", at=kernel.clock.now())

        channel.send = send
        sending = asyncio.create_task(kernel.delivery.send_one(intent.intent_id))
        await entered.wait()
        await kernel.clock.advance_and_drain(60)
        await kernel.clock.advance_and_drain(5)
        assert await sending == "unknown"
        assert kernel.ledger._owner.status()["finalizers"] == 1
        assert await kernel.delivery.send_one(intent.intent_id) == "unknown"
        released.set()
        await spin(lambda: kernel.ledger._owner.status()["finalizers"] == 0)
        audits = await run_sync(kernel.ledger, kernel.ledger.rows, "audit")
        assert len([item for item in audits if item["kind"] == "late_receipt"]) == 1
        assert len(calls) == 1


async def test_failed_receipt_commit_retains_capacity_until_obligation_is_repaired(tmp_path):
    from clytie.storage.finalization import finalizer_scope

    async with owned_kernel(tmp_path) as (kernel, _):
        record, _, _ = await new_record(kernel)
        intent = reply(record)
        await kernel.seal(record["trace_id"], "ok", [intent])
        owner = kernel.ledger._owner

        def break_once(resources, _):
            original = resources.ledger.record_receipt

            def fail(*args, **kwargs):
                resources.ledger.record_receipt = original
                raise OSError("fictional disk failure")

            resources.ledger.record_receipt = fail

        await owner.execute(break_once)
        with pytest.raises(OSError, match="fictional disk failure"):
            await kernel.delivery.send_one(intent.intent_id)
        assert owner.status()["finalizers"] == 1
        row = await run_sync(kernel.ledger, kernel.ledger.get, "intent", intent.intent_id)
        assert row["status"] == "sending"
        # 测试显式修复所注入的故障；产品不得把失败自动声称为已收尾。
        token = next(iter(owner._finalizers))
        with finalizer_scope(token):
            await run_sync(
                kernel.ledger,
                kernel.ledger.record_receipt,
                intent.intent_id,
                1,
                Receipt(intent_id=intent.intent_id, status="sent", at=kernel.clock.now()),
            )
        owner.release_finalizer(token, executor_finished=True, obligations_complete=True)


async def test_reaction_registration_and_send_share_one_reservation(tmp_path):
    from clytie.storage.finalization import current_finalizer

    async with owned_kernel(tmp_path) as (kernel, channel):
        record, invocation, _ = await new_record(kernel)
        kernel.reactions.enabled = False
        await kernel.execute(
            record["trace_id"],
            "echo-tool",
            ToolCall(call_id="call", tool="echo", arguments={}),
            Capability(kernel.clock),
            invocation,
        )
        owner = kernel.ledger._owner
        held = [owner.reserve_finalizer() for _ in range(owner.finalizer_capacity - 1)]
        original = channel.react

        async def react(value, cancel):
            assert current_finalizer(owner) is None
            assert owner.status()["finalizers"] == owner.finalizer_capacity
            return await original(value, cancel)

        channel.react = react
        try:
            await kernel.reactions._send(record["trace_id"], "done")
            assert len(channel.calls) == 1
            assert owner.status()["finalizers"] == len(held)
        finally:
            for token in held:
                owner.release_finalizer(token, executor_finished=True, obligations_complete=True)


async def test_record_tool_reactions_and_delivery_reuse_one_of_sixteen_slots(tmp_path):
    from clytie.kernel.delivery import OwnedFinalization

    async with owned_kernel(tmp_path) as (kernel, channel):
        record, invocation, _ = await new_record(kernel)
        trace = record["trace_id"]
        operation = OwnedFinalization(kernel.delivery)
        kernel.finalizations[trace] = operation
        operation.on_complete(lambda: kernel.finalizations.pop(trace))
        owner = kernel.ledger._owner
        held = [owner.reserve_finalizer() for _ in range(owner.finalizer_capacity - 1)]
        kernel.reactions.interval = 0
        try:
            result = await kernel.execute(
                trace,
                "echo-tool",
                ToolCall(call_id="call", tool="echo", arguments={}),
                Capability(kernel.clock),
                invocation,
            )
            assert result.status == "ok"
            await kernel.seal(trace, "ok", [reply(record)])
            await kernel.delivery.deliver(trace, finalization=operation)
            operation.release()
            await kernel.reactions.drain()
            await spin(lambda: operation.released)
            assert trace not in kernel.finalizations
            assert owner.status()["finalizers"] == len(held)
            assert len(channel.text) == 1
            assert channel.calls[-1].emoji == "✅"
        finally:
            operation.release()
            for token in held:
                owner.release_finalizer(token, executor_finished=True, obligations_complete=True)


async def test_cancelled_queue_future_does_not_release_running_worker_responsibility(tmp_path):
    from clytie.kernel.delivery import OwnedFinalization

    async with owned_kernel(tmp_path) as (kernel, _):
        record, invocation, _ = await new_record(kernel)
        trace = record["trace_id"]
        finalization = OwnedFinalization(kernel.delivery)
        kernel.finalizations[trace] = finalization
        finalization.on_complete(lambda: kernel.finalizations.pop(trace))
        entered, returned = asyncio.Event(), asyncio.Event()

        async def work():
            entered.set()
            await returned.wait()
            await kernel.persist(trace, kernel.ledger.audit, "fictional_completed", trace_id=trace)

        future = await kernel.submit(trace, invocation.actor, work)
        await entered.wait()
        future.cancel()
        finalization.release()
        assert not finalization.released
        assert trace in kernel.finalizations
        returned.set()
        await spin(lambda: finalization.released)
        assert trace not in kernel.finalizations
        assert kernel.ledger._owner.status()["finalizers"] == 0


@pytest.mark.parametrize("local", [False, True])
async def test_deadline_and_caller_cancel_do_not_duplicate_late_finalization(tmp_path, local):
    async with owned_kernel(tmp_path) as (kernel, _):
        if local:
            invocation = await accepted_task(kernel)
        else:
            _, invocation, _ = await new_record(kernel)
        kernel.reactions.enabled = False
        entered, returned = asyncio.Event(), asyncio.Event()
        cleaning = asyncio.Event()
        writing, release_write = threading.Event(), threading.Event()

        class Late(Capability):
            async def execute(self, plan, inv, cancel):
                entered.set()
                try:
                    await returned.wait()
                except asyncio.CancelledError:
                    cleaning.set()
                    await returned.wait()
                return await super().execute(plan, inv, cancel)

        def intercept(resources, _):
            original = resources.ledger.finish_invocation

            def finish(identifier, result, **kwargs):
                if result.status == "cancelled":
                    writing.set()
                    assert release_write.wait(5)
                return original(identifier, result, **kwargs)

            resources.ledger.finish_invocation = finish

        await kernel.ledger._owner.execute(intercept)
        execution = asyncio.create_task(
            kernel.execute(
                invocation.trace_id,
                "echo-tool",
                ToolCall(call_id="call", tool="echo", arguments={}),
                Late(kernel.clock),
                invocation,
                light=local,
                timeout_s=1,
            )
        )
        await entered.wait()
        await kernel.clock.advance_and_drain(1)
        await kernel.clock.advance_and_drain(5)
        await spin(writing.is_set)
        await spin(cleaning.is_set)
        execution.cancel()
        if local:
            # 单次截止在宽限开始时提交，外层取消仍须等待该写入。
            release_write.set()
        with pytest.raises(asyncio.CancelledError):
            await execution
        release_write.set()
        assert kernel.ledger._owner.status()["finalizers"] == 1
        returned.set()
        await spin(lambda: kernel.ledger._owner.status()["finalizers"] == 0)
        rows = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
        assert len(rows) == (2 if local else 1)
        assert rows[-1]["status"] == "cancelled"
        assert rows[-1]["error"]["code"] == "deadline"
        audits = await run_sync(kernel.ledger, kernel.ledger.rows, "audit")
        assert [a["content"]["status"] for a in audits if a["kind"] == "late_result"] == ["ok"]
        if local:
            await kernel.seal(invocation.trace_id, "cancelled")


@pytest.mark.parametrize("reply", ["ok", "error", "exception"])
async def test_queued_light_result_crosses_both_deadlines(tmp_path, monkeypatch, reply):
    async with owned_kernel(tmp_path) as (kernel, _):
        inv = await accepted_task(kernel)
        ledger, trace = kernel.ledger, inv.trace_id
        entered, release = threading.Event(), threading.Event()
        finish = Ledger.finish_invocation

        def delayed(self, *args, **kwargs):
            entered.set()
            assert release.wait(5)
            return finish(self, *args, **kwargs)

        monkeypatch.setattr(Ledger, "finish_invocation", delayed)

        class Reply(Capability):
            async def execute(self, plan, inv, cancel):
                if reply == "exception":
                    raise OSError
                if reply == "error":
                    return ToolResult(
                        call_id=plan.data["call_id"],
                        status="error",
                        content="fictional",
                        data={},
                        error={"code": "OSError", "message": ""},
                    )
                return await super().execute(plan, inv, cancel)

        call = ToolCall(tool="lookup", call_id="second", arguments={})
        pending = asyncio.create_task(
            kernel.execute(
                trace, "local-tool", call, Reply(kernel.clock), inv, light=True, timeout_s=2
            )
        )
        try:
            await spin(entered.is_set)
            kernel.clock.advance(10)
        finally:
            release.set()
        result = await pending
        assert result.error.code == "deadline" and "超时" in result.content
        assert kernel.tokens[trace].reason == "deadline"
        assert (await run_sync(ledger, ledger.get, "record", trace))["cancelled"]
        _, second = await run_sync(ledger, ledger.rows, "invocation")
        assert second["result"] == result.model_dump(mode="json")
        audits = await run_sync(ledger, ledger.rows, "audit")
        late = [item["content"]["status"] for item in audits if item["kind"] == "late_result"]
        assert late == ([] if reply == "exception" else [reply])
        await kernel.seal(trace, "cancelled")
        assert not kernel.task_slots.running


async def test_light_deadline_precedes_parent_cancel_while_commit_notice_is_pending(
    tmp_path, monkeypatch
):
    async with owned_kernel(tmp_path) as (kernel, _):
        inv = await accepted_task(kernel)
        trace = inv.trace_id
        committed, resume = asyncio.Event(), asyncio.Event()
        persist = OwnedFinalization.persist

        async def delayed(self, *args, **kwargs):
            result = await persist(self, *args, **kwargs)
            if kwargs.get("deadline") is not None:
                committed.set()
                await resume.wait()
            return result

        class Waiting(Capability):
            async def execute(self, plan, inv, cancel):
                self.child = cancel
                return await super().execute(plan, inv, cancel)

        monkeypatch.setattr(OwnedFinalization, "persist", delayed)
        tool = Waiting(kernel.clock, block=True)
        call = ToolCall(tool="lookup", call_id="second", arguments={})
        pending = asyncio.create_task(
            kernel.execute(trace, "local-tool", call, tool, inv, light=True, timeout_s=2)
        )
        await spin(lambda: tool.executed)
        parent = kernel.tokens[trace]
        await kernel.clock.advance_and_drain(2)
        await spin(committed.is_set)
        cancel = asyncio.create_task(kernel.cancel(inv.companion_id, inv.actor, "test_group"))
        try:
            await spin(lambda: parent.cancelled)
        finally:
            resume.set()
        result, outcome = await asyncio.gather(pending, cancel)
        _, second = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
        assert parent.reason == outcome == "cancelled"
        assert tool.child.reason == result.error.code == second["error"]["code"] == "deadline"
        assert not kernel.task_slots.running


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_light_deadline_uses_committed_cancellation_order(
    tmp_path, monkeypatch, cancel_first
):
    from .test_isolated_calls import delay_cancel_notice

    async with owned_kernel(tmp_path) as (kernel, _):
        inv = await accepted_task(kernel)
        trace, ledger = inv.trace_id, kernel.ledger
        tool = Capability(kernel.clock, block=True)
        call = ToolCall(tool="lookup", call_id="second", arguments={})
        pending = asyncio.create_task(
            kernel.execute(trace, "local-tool", call, tool, inv, light=True, timeout_s=2)
        )
        cancel = None
        try:
            await spin(lambda: tool.executed)
            parent = kernel.tokens[trace]
            if not cancel_first:
                record = await run_sync(ledger, ledger.get, "record", trace)
                other = inv.actor.model_copy(update={"role": "member", "actor_id": "other"})
                assert (
                    await kernel.cancel(inv.companion_id, other, "test_group", record["task_id"])
                    == "denied"
                )
                original = kernel._cancel_target_in_transaction

                def rollback(*args):
                    assert original(*args)["cancelled"]
                    raise OSError("rollback")

                with monkeypatch.context() as patch:
                    patch.setattr(kernel, "_cancel_target_in_transaction", rollback)
                    with pytest.raises(OSError, match="rollback"):
                        await kernel.cancel(inv.companion_id, inv.actor, "test_group")
                await kernel.clock.advance_and_drain(2)
                await spin(pending.done)
                assert not parent.cancelled and kernel.task_slots.running == {trace}
            committed, notify = delay_cancel_notice(kernel, monkeypatch)
            cancel = asyncio.create_task(kernel.cancel(inv.companion_id, inv.actor, "test_group"))
            await spin(committed.is_set)
            assert not parent.cancelled
            if cancel_first:
                await kernel.clock.advance_and_drain(2)
                await spin(pending.done)
                assert parent.reason == "cancelled"
            result = await pending
            notify.set()
            assert await cancel == "cancelled"
            first, second = await run_sync(ledger, ledger.rows, "invocation")
            assert first["status"] == "ok" and second["result"] == result.model_dump(mode="json")
            assert result.status == "cancelled"
            assert result.error.code == ("cancelled" if cancel_first else "deadline")
            assert not kernel.task_slots.running
        finally:
            if cancel:
                notify.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(*(t for t in (pending, cancel) if t), return_exceptions=True)


async def test_executor_cancelled_error_is_persisted_before_releasing_slot(tmp_path):
    async with owned_kernel(tmp_path) as (kernel, _):
        record, invocation, _ = await new_record(kernel)
        kernel.reactions.enabled = False

        class Cancelled(Capability):
            async def execute(self, plan, inv, cancel):
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await kernel.execute(
                record["trace_id"],
                "echo-tool",
                ToolCall(call_id="call", tool="echo", arguments={}),
                Cancelled(kernel.clock),
                invocation,
            )
        await spin(lambda: kernel.ledger._owner.status()["finalizers"] == 0)
        rows = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
        assert rows[0]["status"] == "cancelled"
