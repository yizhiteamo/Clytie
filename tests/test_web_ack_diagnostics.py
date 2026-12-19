"""Operation evidence survives a cancelled search even when its caller misses the error."""

import asyncio
import sqlite3
from functools import partial

import pytest

from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import ConversationDelivery
from clytie.kernel.ledger import Ledger
from clytie.kernel.service import ImageSealFailure
from clytie.sdk.types import ToolCall
from clytie.storage.owner import StorageBusy, StorageCancelled, StorageFailed

from .log_faults import LOG_MODES, inject_log
from .test_agent import event
from .test_kernel_service import Capability, new_record, reply, setup
from .test_storage_agent import storage  # noqa: F401
from .test_web_ack_acquisition import slot_write
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_task_independent import prepare
from .test_web_task_registration import committed_batches, evidence

SLOT = "task.slot_write_failed"
ACK = "task.feedback_failed"


def diagnostics(kernel):
    return [(name, fields) for _, name, fields in kernel.log.entries if name in (SLOT, ACK)]


def expected(trace, name, kind):
    operation = "acquire_task_slot" if name == SLOT else "register_intents"
    return name, {"trace_id": trace, "operation": operation, "error_type": kind}


def intercept_ack(patch, kernel, fault, timer):
    # Run the real transaction. A missing response and a refused commit leave
    # different durable evidence even though both are failures at the caller.
    register = Ledger.register_intents
    persist = kernel.persist
    rejected = []

    def deny_commit(action, statement, *_):
        if action == sqlite3.SQLITE_TRANSACTION and statement == "COMMIT":
            rejected.append(statement)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def write(db, *args, **kwargs):
        if not kwargs.get("task_ack"):
            return register(db, *args, **kwargs)
        if fault == "reject":
            db.db.set_authorizer(deny_commit)
            try:
                return register(db, *args, **kwargs)
            finally:
                db.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        result = register(db, *args, **kwargs)
        if fault == "lost":
            assert not db.db.in_transaction
            raise TimeoutError("fictional unlisted receipt")
        return result

    async def boundary(*args, **kwargs):
        try:
            return await persist(*args, **kwargs)
        finally:
            if kwargs.get("task_ack") and timer in (0, 1, 2):
                # Expire grace on return, or after one or two ready callbacks.
                loop = asyncio.get_running_loop()
                callback = partial(kernel.clock.advance, kernel.grace)
                for _ in range(timer):
                    callback = partial(loop.call_soon, callback)
                callback()

    patch.setattr(Ledger, "register_intents", write)
    patch.setattr(kernel, "persist", boundary)
    return rejected


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("timer", ["parent_left", 0, 1, 2, "no_expiry"])
@pytest.mark.parametrize("slot", ["ok", "reject", "lost"])
@pytest.mark.parametrize("ack", ["ok", "reject", "lost"])
async def test_cancelled_search_write_evidence(tmp_path, monkeypatch, timer, slot, ack):
    agent, channel, model = await prepare(tmp_path, monkeypatch, "ack")
    kernel, db = agent.kernel, agent.ledger
    batches = committed_batches(monkeypatch)
    ready, resume, stored, armed = (asyncio.Event() for _ in range(4))
    acquire, sleep = kernel._acquire_task_slot, agent.clock.sleep
    rejected_slot = slot_write(monkeypatch, slot, [])
    rejected_ack = intercept_ack(monkeypatch, kernel, ack, timer)
    children = []

    async def slot_command(*args, **kwargs):
        try:
            return await acquire(*args, **kwargs)
        finally:
            stored.set()

    async def alarm(seconds):
        if ready.is_set() and seconds == kernel.grace:
            armed.set()
        await sleep(seconds)

    class PauseRegistration(asyncio.Lock):
        async def __aenter__(self):
            children.append(asyncio.current_task())
            ready.set()
            await resume.wait()
            return await super().__aenter__()

    lane = ConversationDelivery()
    lane.register = PauseRegistration()
    kernel.delivery._conversations["fake", "owner_private"] = lane
    monkeypatch.setattr(kernel, "_acquire_task_slot", slot_command)
    monkeypatch.setattr(agent.clock, "sleep", alarm)
    incoming = event(agent)
    trace = None
    try:
        trace = await agent.receive(incoming)
        await asyncio.gather(ready.wait(), stored.wait())
        lease, token = kernel.finalizations[trace], kernel.tokens[trace]
        row = await run_sync(db, db.get, "record", trace)
        assert bool(row.get("slot_acquired_at")) == (slot != "reject")
        job = asyncio.create_task(
            kernel.cancel(agent.cid, incoming.message.sender, "owner_private", row["task_id"])
        )
        await armed.wait()
        assert token.reason == "cancelled"
        if timer == "parent_left":
            agent.clock.advance(kernel.grace)
            assert await job == "cancelled"
            assert trace not in kernel.image_tasks
        resume.set()
        await asyncio.gather(*children, return_exceptions=True)
        assert await job == "cancelled"
        await agent.drain()
        while lease.tasks:
            await asyncio.gather(*tuple(lease.tasks), return_exceptions=True)

        record = await run_sync(db, db.get, "record", trace)
        intents, attempts, acks = await run_sync(db, lambda: evidence(db, trace))
        audits = await run_sync(db, db.rows, "audit")
        (invocation,) = await run_sync(db, db.rows, "invocation")
        assert token.reason == record["exec_status"] == "cancelled" and record["notified"]
        assert [e.name for e in kernel.events if e.name in ("task.failed", "task.completed")] == [
            "task.failed"
        ]
        assert not batches.get(trace) and not intents and not attempts and not channel.sent
        assert not model.downloads and len(model.requests) == record["model_calls"] == 1
        assert (
            sum(row.get("trace_id") == trace and row["kind"] == "model.usage" for row in audits)
            == 1
        )
        assert [a["reason"] for a in acks] == ([] if ack == "reject" else ["not_accepted"])
        assert all("intent_ids" not in a for a in acks)
        assert rejected_slot == (["COMMIT"] if slot == "reject" else [])
        assert rejected_ack == (["COMMIT"] if ack == "reject" else [])
        assert not kernel.task_slots.running and not kernel.task_slots.pending
        faults = {"reject": "DatabaseError", "lost": "TimeoutError"}
        wanted = [
            expected(trace, name, faults[case])
            for name, case in ((SLOT, slot), (ACK, ack))
            if case in faults
        ]
        assert lease.failed == bool(wanted)
        assert db._owner.status()["finalizers"] == int(bool(wanted))
        assert invocation["status"] == ("pending" if wanted else "cancelled")
        assert diagnostics(kernel) == wanted
    finally:
        resume.set()
        if pending := kernel.finalizations.get(trace):
            # Recover the temporary store only after measuring the obligation.
            await pending.persist(db.restart)
            pending.failed = False
            pending.release()
        await agent.host.close()


def accept(kernel, inv, feedback, *, search=True):
    capability = Capability(kernel.clock)
    capability.image_task = search
    return kernel.execute(
        inv.trace_id,
        "echo-tool",
        ToolCall(call_id="echo", tool="echo", arguments={}),
        capability,
        inv,
        on_accepted=feedback,
        recheck=lambda: None,
    )


@pytest.mark.parametrize("failure", [StorageBusy, StorageCancelled, StorageFailed])
async def test_overlapping_search_errors_stay_attributed(tmp_path, monkeypatch, failure):
    kernel, _, _ = setup(tmp_path)
    _, first, _ = await new_record(kernel, name="first")
    row, second, _ = await new_record(kernel, name="second")
    acquire = kernel.ledger.acquire_task_slot
    slot_error = failure()
    ack_error = type("FictionalSensitiveName", (Exception,), {})("fictional secret")
    waiting, registered = asyncio.Event(), asyncio.Event()

    def slot(trace, *args):
        if trace == first.trace_id:
            raise slot_error
        return acquire(trace, *args)

    def register(*args, **kwargs):
        raise ack_error

    async def slow_feedback(*, acceptance):
        waiting.set()
        await registered.wait()

    async def ack(*, acceptance):
        await waiting.wait()
        try:
            write = kernel.business_registration(
                second.trace_id, task_ack=True, acceptance=acceptance
            )
            await write([reply(row)])
        finally:
            registered.set()

    monkeypatch.setattr(kernel.ledger, "acquire_task_slot", slot)
    monkeypatch.setattr(kernel.ledger, "register_intents", register)
    left, right = await asyncio.gather(
        accept(kernel, first, slow_feedback), accept(kernel, second, ack), return_exceptions=True
    )
    assert left is slot_error
    assert isinstance(right, ImageSealFailure) and right.__cause__ is ack_error
    assert sorted(diagnostics(kernel)) == sorted(
        [expected(first.trace_id, SLOT, failure.__name__), expected(second.trace_id, ACK, "other")]
    )
    assert "FictionalSensitiveName" not in str(kernel.log.entries)
    assert "fictional secret" not in str(kernel.log.entries)


@pytest.mark.parametrize("mode", LOG_MODES)
@pytest.mark.parametrize("double", [False, True])
async def test_unavailable_logger_preserves_write_errors(tmp_path, monkeypatch, double, mode):
    kernel, _, _ = setup(tmp_path)
    row, inv, _ = await new_record(kernel)
    slot_error, ack_error = StorageFailed(), StorageBusy()
    attempts = inject_log(monkeypatch, kernel.log, mode, SLOT, ACK)

    def slot(*args):
        raise slot_error

    def register(*args, **kwargs):
        raise ack_error

    async def feedback(*, acceptance):
        write = kernel.business_registration(inv.trace_id, task_ack=True, acceptance=acceptance)
        await write([reply(row)])

    monkeypatch.setattr(kernel.ledger, "acquire_task_slot", slot)
    monkeypatch.setattr(kernel.ledger, "register_intents", register)
    with pytest.raises(ImageSealFailure if double else StorageFailed) as caught:
        await accept(kernel, inv, feedback if double else None)
    if double:
        assert caught.value.__cause__ is ack_error
    else:
        assert caught.value is slot_error
    wanted = [expected(inv.trace_id, SLOT, "StorageFailed")]
    if double:
        wanted.append(expected(inv.trace_id, ACK, "StorageBusy"))
    assert sorted(attempts) == sorted(wanted)


@pytest.mark.parametrize("mode", LOG_MODES)
@pytest.mark.parametrize("stage", ["reaction", "preparation", "after_registration"])
async def test_late_feedback_error_is_not_a_write_error(tmp_path, monkeypatch, stage, mode):
    kernel, _, _ = setup(tmp_path)
    row, inv, _ = await new_record(kernel)
    resume = asyncio.Event()
    child = asyncio.get_running_loop().create_future()

    class UntrustedCause(Exception):
        def __bool__(self):
            raise AssertionError("must not test the truth of a cause")

    cause = UntrustedCause("fictional reason")
    failure = type("UntrustedName", (ValueError,), {})("fictional feedback error")
    attempts = inject_log(monkeypatch, kernel.log, mode, ACK, SLOT)

    async def pause(*args, **kwargs):
        child.set_result(asyncio.current_task())
        await resume.wait()
        raise failure from cause

    async def feedback(*, acceptance):
        if stage == "after_registration":
            write = kernel.business_registration(inv.trace_id, task_ack=True, acceptance=acceptance)
            assert await write([reply(row)])
        await pause()

    if stage == "reaction":
        monkeypatch.setattr(kernel.reactions, "request", pause)
    caller = asyncio.create_task(accept(kernel, inv, feedback))
    executor = await child
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    resume.set()
    (caught,) = await asyncio.gather(executor, return_exceptions=True)
    assert caught is failure and failure.__cause__ is cause
    assert attempts == [(ACK, {"trace_id": inv.trace_id, "error_type": "ValueError"})]


@pytest.mark.parametrize("case", ["ordinary", "refused", "cancelled", "deadline"])
async def test_no_false_search_write_failure(tmp_path, monkeypatch, case):
    kernel, _, _ = setup(tmp_path)
    row, inv, _ = await new_record(kernel)

    def slot(*args):
        if case == "ordinary":
            raise StorageBusy()
        if case == "cancelled":
            raise asyncio.CancelledError
        return False

    async def feedback(*, acceptance):
        if case == "cancelled":
            raise ValueError("fictional preparation failure")
        if case == "deadline":
            kernel.clock.advance(700)
            write = kernel.business_registration(inv.trace_id, task_ack=True, acceptance=acceptance)
            assert not await write([reply(row)])

    if case != "deadline":
        monkeypatch.setattr(kernel.ledger, "acquire_task_slot", slot)
    if case == "ordinary":
        with pytest.raises(StorageBusy):
            await accept(kernel, inv, None, search=False)
    elif case == "cancelled":
        with pytest.raises(ValueError, match="fictional preparation"):
            await accept(kernel, inv, feedback)
    else:
        assert (await accept(kernel, inv, feedback)).status == "cancelled"
    assert not diagnostics(kernel)
