"""An image search may finish its last model call before its record expires."""

import asyncio
import sqlite3
import threading
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock

import pytest

from clytie.agent.routing import error
from clytie.agent.web_sharing import Selection
from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.ledger import Ledger
from clytie.sdk.types import ModelTurn
from clytie.storage.owner import Command

from .test_agent import event
from .test_storage_agent import storage  # noqa: F401
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_sharing import choose, group, read_page, register_web_models, setup

NOTICE = "The fictional library is closed."


def business(db, trace):
    return {i["intent_id"]: i for i in db.intents(trace) if not i["status_reaction"]}


def committed_batches(monkeypatch):
    """Observe every committed business ID, even if later removed or never attempted."""
    transaction = Ledger.transaction
    history = {}

    @contextmanager
    def observe(db, **kwargs):
        with transaction(db, **kwargs):
            yield
        assert not db.db.in_transaction
        for row in db.rows("intent"):
            if not row["status_reaction"]:
                history.setdefault(row["trace_id"], {}).setdefault(row["intent_id"], row)

    monkeypatch.setattr(Ledger, "transaction", observe)
    return history


def from_owner(action):
    loop = asyncio.get_running_loop()

    def cross():
        done = threading.Event()

        def advance():
            action()
            done.set()

        loop.call_soon_threadsafe(advance)
        assert done.wait(10)

    return cross


def evidence(db, trace):
    rows = business(db, trace)
    attempts = [r for r in db.rows("attempt") if r["intent_id"] in rows]
    audits = [r for r in db.rows("audit") if r.get("trace_id") == trace]
    return rows, attempts, [r for r in audits if r["kind"] == "task.ack"]


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "point,second",
    [
        ("pick", 19),
        ("pick", 20),
        ("recheck", 21),
        ("group", 20),
        ("plain", 19),
        ("plain", 20),
        ("invalid", 19),
        ("invalid", 20),
        ("invalid", 21),
        ("rewrite", 20),
        ("construct", 20),
        ("decision", 20),
        ("decided", 20),
        ("committed", 20),
        ("registered", 20),
        ("ack", 19),
        ("ack", 20),
        ("ack", 21),
    ],
)
async def test_failed_search_registration(tmp_path, monkeypatch, point, second):
    first = read_page(3, image_task=True)
    first["text"] = "Checking the fictional library."
    a, c, m = await setup(tmp_path, monkeypatch, first, tasks={"default_deadline_seconds": 20})
    await register_web_models(a, m, tmp_path)
    a.config["replies"] = {"fallback_private": NOTICE}
    if point == "ack":
        features = c.features().model_copy(update={"supports_react": False})
        c.features = lambda: features
    history = committed_batches(monkeypatch)
    initial, seen, crossed, drafted, registered = [], [], [], [], []
    fault, claimed, observers = [], [], []
    # StoreHandle normally builds a fresh wrapper on each lookup.
    if point == "plain":
        monkeypatch.setattr(a.ledger, "get", a.ledger.get)

    @asynccontextmanager
    async def reject_read(owner, operation, target, params, trace):
        caller = asyncio.current_task()
        submit = getattr(owner, operation)

        def denied(*args, **kw):
            # Install the real SQLite denial only inside this one owner command.
            db = a.ledger.db
            db.set_authorizer(
                lambda op, name, *_: (
                    sqlite3.SQLITE_DENY
                    if op == sqlite3.SQLITE_READ and name == "record"
                    else sqlite3.SQLITE_OK
                )
            )
            try:
                return target(*args, **kw)
            except sqlite3.DatabaseError:
                fault.append(True)
                raise
            finally:
                db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

        async def once(fn, *args, **kw):
            if not claimed and asyncio.current_task() is caller and fn == target and args == params:
                claimed.append(trace)
                return await submit(denied, *args, **kw)
            return await submit(fn, *args, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(owner, operation, once)
            # A different task can read this same record before validation reaches storage.
            observers.append(await asyncio.create_task(owner.read(a.ledger.get, "record", trace)))
            yield

    def advance():
        assert not crossed and a.clock.monotonic() == 18
        crossed.append(point)
        a.clock.advance(second - 18)

    async def last(req, token):
        initial.append(await run_sync(a.ledger, lambda: evidence(a.ledger, req.trace_id)))
        a.clock.advance(18)
        usage = {"input_tokens": 53, "output_tokens": 7}
        if point in ("pick", "recheck", "group", "plain", "rewrite"):
            return ModelTurn(
                usage=usage,
                **choose(*(() if point in ("plain", "rewrite") else (1,)), text="Fictional index"),
            )
        return error("invalid_response").model_copy(
            update={"usage": ModelTurn(usage=usage, **choose()).usage}
        )

    m.turns.append(last)
    if point == "rewrite":
        check = a.outbound.check

        async def block(text, *args, **kw):
            if text == "Fictional index":
                return {"privacy": ["example"]}
            return await check(text, *args, **kw)

        async def timeout(*args):
            advance()
            raise TimeoutError

        monkeypatch.setattr(a.outbound, "check", block)
        m.turns.append(timeout)
    valid, outgoing, persist = Selection.valid, a.outgoing, OwnedFinalization.persist

    async def selecting(self, finalization):
        seen.append(True)
        if len(seen) == (2 if point == "recheck" else 1):
            advance()
            pairs = [(slot.key, slot.asset) for slot in self.slots]
            async with reject_read(
                finalization, "read", self.scope.live, (pairs,), self.scope.trace
            ):
                return await valid(self, finalization)
        return await valid(self, finalization)

    async def draft(*args, **kw):
        if kw.get("fallback"):
            drafted.append(True)
            if point == "construct":
                advance()
        elif point == "plain":
            advance()
            trace = args[0]
            async with reject_read(
                a.kernel.finalizations[trace], "persist", a.ledger.get, ("record", trace), trace
            ):
                return await outgoing(*args, **kw)
        return await outgoing(*args, **kw)

    async def account(self, fn, *args, **kw):
        result = await persist(self, fn, *args, **kw)
        if (
            point == "invalid"
            and initial
            and getattr(fn, "__name__", None) == "audit_on_time_model_result"
        ):
            advance()
        return result

    monkeypatch.setattr(Selection, "valid", selecting)
    monkeypatch.setattr(a, "outgoing", draft)
    monkeypatch.setattr(OwnedFinalization, "persist", account)
    select = AsyncMock(wraps=a.reply_notices.select)
    monkeypatch.setattr(a.reply_notices, "select", select)
    cross = from_owner(advance)
    seal, register, begin = Ledger.seal, Ledger._register, Command.begin_commit
    worker = threading.local()

    def sealing(db, trace, status, *args, **kw):
        worker.failure = status == "error"
        try:
            result = seal(db, trace, status, *args, **kw)
            if worker.failure and point == "committed":
                assert not db.db.in_transaction
                cross()
            return result
        finally:
            worker.failure = False

    def registration(db, row, intents, **kw):
        register(db, row, intents, **kw)
        if getattr(worker, "failure", False) and intents:
            assert db.db.in_transaction and all(db.get("intent", i.intent_id) for i in intents)
            registered.extend(i.intent_id for i in intents)
            if point in ("registered", "ack"):
                cross()

    def decision(command, *args, **kw):
        target = getattr(worker, "failure", False) and registered and not crossed
        if target and point == "decision":
            cross()
        begin(command, *args, **kw)
        if target and point == "decided":
            cross()

    monkeypatch.setattr(Ledger, "seal", sealing)
    monkeypatch.setattr(Ledger, "_register", registration)
    monkeypatch.setattr(Command, "begin_commit", decision)
    trace = None
    try:
        trace = await a.receive(group(a) if point == "group" else event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        final, attempts, ack = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        old, prior, previous_ack = initial[0]
        assert crossed == [point]
        assert len(fault) == int(point in ("pick", "plain", "recheck", "group"))
        assert claimed == [r["trace_id"] for r in observers] == [trace] * len(fault)
        assert len(seen) == {"pick": 1, "recheck": 2, "group": 1}.get(point, 0)
        assert row["exec_status"] == "error" and row["notified"]
        code = (
            "agent_error" if fault else "outbound_blocked" if point == "rewrite" else "model_error"
        )
        assert row["error"]["code"] == code
        assert row["model_calls"] == len(m.requests) == 2 + int(point == "rewrite")
        audit = [
            r
            for r in await run_sync(a.ledger, a.ledger.rows, "audit")
            if r.get("trace_id") == trace
        ]
        assert [r["code"] for r in audit if r["kind"] == "agent.failed"] == [code]
        usage = [r for r in audit if r["kind"] == "model.usage" and r.get("input_tokens") == 53]
        assert len(usage) == 1
        u = usage[0]
        assert (u["plugin"], u["purpose"], u["timing"], u["duration_ms"], u["output_tokens"]) == (
            "picture-model-0",
            "reply",
            "on_time",
            18 * 1000,
            7,
        )
        assert [e.name for e in a.kernel.events if e.name in ("task.completed", "task.failed")] == [
            "task.failed"
        ]
        assert not a.kernel.task_slots.running and trace not in a.kernel.image_tasks
        assert a.ledger._owner.status()["finalizers"] == int(point == "plain")
        if point == "ack":
            assert len(old) == len(prior) == len(ack) == len(registered) == 1
            assert prior[0]["receipt"]["status"] == "sent"
            assert (
                ack == previous_ack
                and ack[0]["reason"] == "sent"
                and ack[0]["intent_ids"] == list(old)
            )
            assert not old.keys() & set(registered)
        assert {k: final[k] for k in old} == old
        assert [r for r in attempts if r["intent_id"] in old] == prior
        if point in ("registered", "decision", "decided", "committed"):
            assert len(registered) == 1
        keep = second < 20 or point in ("committed", "decided")
        expected = set(registered) if keep else set()
        assert history.get(trace, {}).keys() - old.keys() == expected
        assert final.keys() - old.keys() == expected
        assert len(attempts) - len(prior) == int(second < 20)
        assert len(c.sent) == len(prior) + int(second < 20)
        if keep:
            assert len(expected) == 1
            key = registered[0]
            assert (
                history[trace][key]["status"] == "pending" and history[trace][key]["attempts"] == 0
            )
            assert final[key]["parts"][0]["text"] == NOTICE
            assert final[key]["status"] == ("sent" if second < 20 else "failed")
        if second >= 20 and point in ("pick", "plain", "recheck", "invalid", "rewrite", "group"):
            assert not drafted and not select.await_count
    finally:
        # Only the synthetic read fault can leave a finished read holding its lease.
        pending = a.kernel.finalizations.get(trace)
        if point == "plain" and fault and pending and not pending.leases and not pending.tasks:
            pending.failed = False
            pending.release()
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "point", ["lock", "select", "check", "lane", "aggregate", "superseded", "retry", "recovered"]
)
async def test_search_notice_boundary(tmp_path, monkeypatch, point):
    from clytie.kernel.delivery import ConversationDelivery

    outage = point in ("retry", "recovered")
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3, image_task=True),
        tasks={"default_deadline_seconds": 20},
        model_outage={"retry_backoff_seconds": [0]},
    )
    await register_web_models(a, m, tmp_path)
    a.config["replies"] = {"source": "generated", "fallback_private": "unused"}
    notices = a.reply_notices
    notices.saved = {"candidates": {"fallback": [NOTICE]}}
    history = committed_batches(monkeypatch)
    crossed, parents = [], []

    def advance():
        assert not crossed and a.clock.monotonic() == 18
        crossed.append(point)
        if point == "superseded":
            parents[0].cancel("superseded")
        a.clock.advance(1 if point == "recovered" else 2)

    async def final(req, token):
        parents.append(a.kernel.tokens[req.trace_id])
        a.clock.advance(18)
        return error("transient" if outage else "invalid_response")

    if outage:
        m.turns.append({"finish": "error", "error": {"code": "transient", "message": "fixture"}})
    m.turns.append(final)

    class DelayedLock(asyncio.Lock):
        async def __aenter__(self):
            await self.acquire()

            def release():
                advance()
                self.release()

            asyncio.get_running_loop().call_soon(release)
            return await super().__aenter__()

    if point == "lock":
        notices.send_locks["fallback"] = DelayedLock()
    elif point == "lane":
        lane = ConversationDelivery()
        lane.register = DelayedLock()
        a.kernel.delivery._conversations["fake", "owner_private"] = lane
    select, check, aggregate = notices.select, a.outbound.check, Ledger._aggregate
    selected = []

    async def selecting(kind):
        selected.append(kind)
        text = await select(kind)
        if point in ("select", "retry", "recovered"):
            advance()
        return text

    async def checking(text, *args, **kwargs):
        result = await check(text, *args, **kwargs)
        if point == "check" and text == NOTICE:
            advance()
        return result

    cross = from_owner(advance)

    def aggregating(db, trace):
        aggregate(db, trace)
        if point in ("aggregate", "superseded") and not crossed and business(db, trace):
            assert db.db.in_transaction
            cross()

    monkeypatch.setattr(notices, "select", selecting)
    monkeypatch.setattr(a.outbound, "check", checking)
    monkeypatch.setattr(Ledger, "_aggregate", aggregating)
    draft = AsyncMock(wraps=a.outgoing)
    monkeypatch.setattr(a, "outgoing", draft)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, _ = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        sent = point == "recovered"
        assert crossed == [point] and len(parents) == 1
        assert parents[0].reason == ("superseded" if point == "superseded" else None)
        assert row["exec_status"] == ("cancelled" if point == "superseded" else "error")
        assert row["model_calls"] == len(m.requests) == 2 + int(outage)
        assert selected == ([] if point == "lock" else ["fallback"])
        assert draft.await_count == int(point in ("lane", "aggregate", "superseded", "recovered"))
        assert history.get(trace, {}).keys() == rows.keys()
        assert len(rows) == len(attempts) == len(c.sent) == int(sent)
        assert notices.last_sent == ({"fallback": NOTICE} if sent else {})
        if outage:
            state = a.model_outage.current
            assert row["error"]["code"] == "model_unreachable"
            assert (state.failures, state.notices) == (1, int(sent)) and not state.notified
    finally:
        a.model_outage.stop()
        if a.model_outage.worker:
            await a.model_outage.worker
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("payload", ["text", "photo", "caption", "empty", "invalid", "frame"])
@pytest.mark.parametrize("second", [19, 20, 21])
async def test_search_batch_at_commit(tmp_path, monkeypatch, payload, second):
    first = read_page(3, image_task=True)
    images = payload not in ("text", "empty")
    last = choose(
        *((1,) if images else ()),
        text="Fixture" if payload in ("text", "caption", "invalid") else "",
    )
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        first,
        last,
        formats=("GIF", True) if payload == "frame" else None,
        tasks={"default_deadline_seconds": 20},
    )
    await register_web_models(a, m, tmp_path)
    history = committed_batches(monkeypatch)
    inside = []
    if payload == "invalid":
        monkeypatch.setattr(Selection, "valid", AsyncMock(return_value=False))
    end = Ledger._end_execution
    jump = from_owner(lambda: a.clock.advance(second))

    def finish(db, row, status, error):
        end(db, row, status, error)
        if status == "ok":
            assert db.db.in_transaction
            inside.append(business(db, row["trace_id"]))
            jump()

    monkeypatch.setattr(Ledger, "_end_execution", finish)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, _ = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        (batch,) = inside
        assert bool(batch) == (payload not in ("empty", "invalid"))
        assert any(r.get("web_image_sources") for r in batch.values()) == (
            images and payload != "invalid"
        )
        assert all(not r["attempts"] for r in batch.values())
        if payload in ("photo", "caption", "frame"):
            assert len(batch) >= 2
        expected = batch if second < 20 else {}
        assert history.get(trace, {}) == expected
        assert rows.keys() == expected.keys()
        assert len(attempts) == len(expected) == len(c.sent)
        assert row["exec_status"] == ("ok" if second < 20 else "cancelled")
        assert row["notified"] and len(m.requests) == 2
        assert a.ledger._owner.status()["finalizers"] == 0
    finally:
        await a.host.close()
