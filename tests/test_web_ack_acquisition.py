"""Exercise both orders of the slot write and an independent acceptance transaction."""

import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.ledger import Ledger
from clytie.kernel.service import ImageSealFailure
from clytie.storage.owner import StorageBusy, StorageCancelled, StorageFailed

from .test_agent import event
from .test_storage_agent import storage  # noqa: F401
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_task_independent import prepare
from .test_web_task_registration import committed_batches, evidence, from_owner

pytestmark = pytest.mark.usefixtures("owned_agent")


def slot_write(monkeypatch, fault, order):
    acquire = Ledger.acquire_task_slot
    refused = []

    def reject(action, statement, *_):
        if action == sqlite3.SQLITE_TRANSACTION and statement == "COMMIT":
            refused.append(statement)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def write(db, trace, *args):
        order.append("slot")
        if fault == "reject":
            db.db.set_authorizer(reject)
            try:
                return acquire(db, trace, *args)
            finally:
                db.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        if isinstance(fault, type):
            raise fault()
        result = acquire(db, trace, *args)
        if fault == "lost":
            raise TimeoutError("slot receipt unavailable")
        return result

    monkeypatch.setattr(Ledger, "acquire_task_slot", write)
    return refused


def arrange_registration(agent, monkeypatch, slot_first, second, lose_ack, order, prior):
    """Hold the actual owner command, never the registration lock on the event loop."""
    slots = agent.kernel.task_slots
    requested = threading.Event()
    feedback_done = threading.Event()
    finished = asyncio.Event()
    tokens = []
    # Pin the handle wrapper so only this command can signal the rendezvous.
    method = agent.ledger.acquire_task_slot
    monkeypatch.setattr(agent.ledger, "acquire_task_slot", method)
    persist = OwnedFinalization.persist
    deliver = agent.kernel.delivery._owned_deliver
    register = Ledger.register_intents
    outgoing = agent.outgoing

    def submit(owner, fn, *args, **kwargs):
        if fn is method:
            requested.set()
            asyncio.current_task().add_done_callback(lambda _: finished.set())
        return persist(owner, fn, *args, **kwargs)

    async def draft(*args, **kwargs):
        if kwargs.get("task_ack") and slot_first:
            await finished.wait()
        return await outgoing(*args, **kwargs)

    async def send(*args):
        try:
            return await deliver(*args)
        finally:
            feedback_done.set()

    def advance():
        if not slot_first:
            assert slots.running == {"other"} and len(slots.pending) == 1
            agent.clock.advance(7)
            slots.release("other")
        (trace,) = slots.running
        token = agent.kernel.tokens[trace]
        tokens.append(token)
        if prior:
            token.cancel(prior)
        agent.clock.advance(second)

    tick = from_owner(advance)

    def write(db, trace, intents, **kwargs):
        if not kwargs.get("task_ack"):
            return register(db, trace, intents, **kwargs)
        tick()
        assert requested.wait(5)
        order.append("ack")
        result = register(db, trace, intents, **kwargs)
        if lose_ack:
            assert not db.db.in_transaction
            raise TimeoutError("ack receipt unavailable")
        return result

    # For the second order, don't let a slot error escape before the ACK
    # executor has unwound. The two storage commands still serialize normally.
    acquire = Ledger.acquire_task_slot

    def after_feedback(db, *args):
        if not slot_first and lose_ack:
            assert feedback_done.wait(5)
        return acquire(db, *args)

    monkeypatch.setattr(OwnedFinalization, "persist", submit)
    monkeypatch.setattr(agent, "outgoing", draft)
    monkeypatch.setattr(agent.kernel.delivery, "_owned_deliver", send)
    monkeypatch.setattr(Ledger, "register_intents", write)
    monkeypatch.setattr(Ledger, "acquire_task_slot", after_feedback)
    return tokens, finished


@pytest.mark.parametrize("slot_first", [True, False])
@pytest.mark.parametrize("fault", ["ok", "reject", "lost"])
@pytest.mark.parametrize("second", [19, 20, 21])
async def test_slot_and_ack_deadline(tmp_path, monkeypatch, slot_first, fault, second):
    await check_join(tmp_path, monkeypatch, slot_first, fault, second)


@pytest.mark.parametrize("slot_first", [True, False])
@pytest.mark.parametrize("fault", ["ok", "reject", "lost"])
@pytest.mark.parametrize("second", [19, 20])
async def test_unconfirmed_ack_does_not_seal(tmp_path, monkeypatch, slot_first, fault, second):
    await check_join(tmp_path, monkeypatch, slot_first, fault, second, lose_ack=True)


@pytest.mark.parametrize("prior", ["superseded", "cancelled"])
@pytest.mark.parametrize("fault", ["ok", "reject", "lost"])
async def test_ack_existing_reason(tmp_path, monkeypatch, prior, fault):
    await check_join(tmp_path, monkeypatch, True, fault, 20, prior=prior)


@pytest.mark.parametrize("error", [StorageBusy, StorageCancelled, StorageFailed])
async def test_slot_storage_error_at_expiry(tmp_path, monkeypatch, error):
    await check_join(tmp_path, monkeypatch, False, error, 20)


async def check_join(home, patch, slot_first, fault, second, *, lose_ack=False, prior=None):
    agent, channel, model = await prepare(home, patch, "ack" if slot_first else "gap")
    agent.config["replies"] = {"fallback_private": "Fictional notice" if lose_ack else ""}
    kernel = agent.kernel
    start = agent.clock.now()
    order, seals, unknown = [], [], []
    history = committed_batches(patch)
    refused = slot_write(patch, fault, order)
    tokens, finished = arrange_registration(
        agent, patch, slot_first, second, lose_ack, order, prior
    )
    settle, seal = agent._settle_record, Ledger.seal

    def observe(db, trace, status, *args, **kwargs):
        seals.append(status)
        return seal(db, trace, status, *args, **kwargs)

    async def collect(*args, **kwargs):
        try:
            await settle(*args, **kwargs)
        except ImageSealFailure as exc:
            unknown.append(exc.__cause__)

    patch.setattr(Ledger, "seal", observe)
    patch.setattr(agent, "_settle_record", collect)
    trace = None
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert order == (["slot", "ack"] if slot_first else ["ack", "slot"])
        assert finished.is_set()
        assert refused == (["COMMIT"] if fault == "reject" else [])
        (token,) = tokens
        db = agent.ledger
        row = await run_sync(db, db.get, "record", trace)
        (inv,) = await run_sync(db, db.rows, "invocation")
        rows, attempts, audits = await run_sync(db, lambda: evidence(db, trace))
        log = await run_sync(db, db.rows, "audit")
        uses = [e["timing"] for e in log if e["kind"] == "model.usage"]
        notifications = [
            e.name for e in kernel.events if e.name in ("task.completed", "task.failed")
        ]
        assert row["task_id"] and not kernel.task_slots.running and not kernel.task_slots.pending
        if fault in ("ok", "lost"):
            grant = start + timedelta(seconds=0 if slot_first else 7)
            assert datetime.fromisoformat(row["slot_acquired_at"]) == grant
            assert datetime.fromisoformat(row["deadline"]) == grant + timedelta(seconds=20)
        else:
            assert not row.get("slot_acquired_at") and not row.get("deadline")
        assert history.get(trace, {}).keys() == rows.keys()
        (ack,) = audits
        allowed = second < 20 and not prior
        if allowed:
            assert ack["reason"] == "sent" and len(ack["intent_ids"]) == 1
            assert set(ack["intent_ids"]) <= rows.keys()
        else:
            assert ack["reason"] == "not_accepted" and "intent_ids" not in ack
        success = allowed and not lose_ack and fault == "ok"
        assert len(model.requests) == row["model_calls"] == 1 + int(success)
        assert uses == ["on_time"] * len(model.requests)
        assert bool(model.downloads) == success
        unresolved = lose_ack or fault != "ok"
        assert db._owner.status()["finalizers"] == int(unresolved)
        if unresolved:
            assert kernel.finalizations[trace].failed and inv["status"] == "pending"
        if lose_ack:
            assert not seals and not notifications and not row["notified"]
            assert row["exec_status"] == "running" and not row["cancelled"]
            assert len(unknown) == 1 and str(unknown[0]) == "ack receipt unavailable"
            assert not attempts and not channel.sent and len(rows) == int(allowed)
            if fault != "ok":
                expected = "TimeoutError" if fault == "lost" else "DatabaseError"
                assert any(
                    name == "task.slot_write_failed" and fields["error_type"] == expected
                    for _, name, fields in kernel.log.entries
                )
            return
        assert not unknown and row["notified"] and seals == [row["exec_status"]]
        assert len(rows) == len(attempts) == len(channel.sent) == int(allowed) + int(success)
        assert all(a["receipt"]["status"] == "sent" for a in attempts)
        assert notifications == ["task.completed" if success else "task.failed"]
        if fault != "ok":
            code = (
                fault.code
                if isinstance(fault, type)
                else {"reject": "agent_error", "lost": "model_error"}[fault]
            )
            assert row["error"]["code"] == code
            assert [r["code"] for r in log if r["kind"] == "agent.failed"] == [code]
            assert row["exec_status"] == ("cancelled" if prior else "error")
            assert token.reason == prior
        else:
            assert row["exec_status"] == inv["status"] == ("ok" if success else "cancelled")
            assert token.reason == (prior or (None if success else "deadline"))
    finally:
        kernel.task_slots.release("other")
        if pending := kernel.finalizations.get(trace):
            # Only after checking the unresolved obligation, simulate restart of the fixture.
            await pending.persist(agent.ledger.restart)
            pending.failed = False
            pending.release()
        await agent.host.close()


@pytest.mark.parametrize("lost", [True, False])
async def test_late_acquisition_failure_after_user_cancel(tmp_path, monkeypatch, lost):
    from clytie.kernel.delivery import ConversationDelivery

    agent, channel, model = await prepare(tmp_path, monkeypatch, "ack")
    kernel = agent.kernel
    sleep = agent.clock.sleep
    waiting, resume, timer = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []
    slot_write(monkeypatch, "lost", order)
    register = Ledger.register_intents
    tasks = []
    acquire = kernel._acquire_task_slot

    async def capture(*args):
        tasks.append(asyncio.current_task())
        return await acquire(*args)

    async def arm(seconds):
        if waiting.is_set() and seconds == kernel.grace:
            timer.set()
        await sleep(seconds)

    class HoldRegistration(asyncio.Lock):
        async def __aenter__(self):
            waiting.set()
            await resume.wait()
            return await super().__aenter__()

    def feedback(*args, **kwargs):
        result = register(*args, **kwargs)
        if lost and kwargs.get("task_ack"):
            raise TimeoutError("feedback unavailable")
        return result

    lane = ConversationDelivery()
    lane.register = HoldRegistration()
    kernel.delivery._conversations["fake", "owner_private"] = lane
    monkeypatch.setattr(kernel, "_acquire_task_slot", capture)
    monkeypatch.setattr(agent.clock, "sleep", arm)
    monkeypatch.setattr(Ledger, "register_intents", feedback)
    incoming = event(agent)
    trace = None
    try:
        trace = await agent.receive(incoming)
        await waiting.wait()
        (slot,) = tasks
        await asyncio.wait([slot])
        token = kernel.tokens[trace]
        lease = kernel.finalizations[trace]
        db = agent.ledger
        row = await run_sync(db, db.get, "record", trace)
        cancel = asyncio.create_task(
            kernel.cancel(agent.cid, incoming.message.sender, "owner_private", row["task_id"])
        )
        await timer.wait()
        agent.clock.advance(kernel.grace)
        assert await cancel == "cancelled"
        await agent.drain()
        closed = await run_sync(db, db.get, "record", trace)
        assert closed["notified"] and closed["exec_status"] == "cancelled"
        resume.set()
        await asyncio.gather(*tuple(lease.tasks), return_exceptions=True)
        assert token.reason == "cancelled" and await run_sync(db, db.get, "record", trace) == closed
        rows, attempts, audits = await run_sync(db, lambda: evidence(db, trace))
        assert [r["reason"] for r in audits] == ["not_accepted"]
        assert not rows and not attempts and not channel.sent and not model.downloads
        assert len(model.requests) == 1 and lease.failed
        assert db._owner.status()["finalizers"] == 1
        assert sum(e.name == "task.failed" for e in kernel.events) == 1
        errors = [name for level, name, _ in kernel.log.entries if level == "error"]
        assert errors.count("task.slot_write_failed") == 1
        assert errors.count("task.feedback_failed") == int(lost)
    finally:
        resume.set()
        if pending := kernel.finalizations.get(trace):
            await pending.persist(agent.ledger.restart)
            pending.failed = False
            pending.release()
        await agent.host.close()
