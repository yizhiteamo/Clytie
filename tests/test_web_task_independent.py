"""Independent business batches issued by the same image-search record."""

import asyncio
from datetime import datetime, timedelta

import pytest

from clytie.backup.coordination import run_sync
from clytie.kernel.ledger import Ledger
from clytie.storage.owner import Command

from .log_faults import LOG_MODES, inject_log
from .test_agent import event
from .test_feed_agent import FeedChannel
from .test_memory_agent import tool
from .test_storage_agent import storage  # noqa: F401
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_sharing import choose, read_page, register_web_models, setup
from .test_web_task_registration import committed_batches, evidence, from_owner


async def prepare(home, monkeypatch, case):
    a, c, m = await setup(
        home, monkeypatch, tasks={"default_deadline_seconds": 20, "max_concurrent": 1}
    )
    await register_web_models(a, m, home)
    first = read_page(3, image_task=True)
    if case in ("ack", "gap", "queued"):
        features = c.features().model_copy(update={"supports_react": False})
        c.features = lambda: features
        first["text"] = "Checking a fictional picture."
        if case != "ack":
            assert a.kernel.task_slots.request("other", None).done()
        m.turns.append(first)
    else:
        c = FeedChannel(a.clock)
        a.kernel.delivery.channels["fake"] = c
        a.config["feed"] = {
            "account": "fake",
            "scene": "public_group",
            "visibility": "public",
            "max_chars": 30,
        }
        a.kernel.delivery.feed_config = a.config["feed"]
        if case.startswith("delete"):
            m.turns.extend([tool("core_post_feed", text="fixture"), choose(text="done")])
            await a.receive(event(a))
            await a.drain()
            assert len(c.posts) == 1
            action = tool("core_delete_feed", number=1)
        else:
            action = tool("core_post_feed", text="second")
        if case.endswith("_same"):
            first["tool_calls"].extend(action["tool_calls"])
            m.turns.append(first)
        else:
            m.turns.extend([first, action])
    m.turns.append(choose(text="done"))
    return a, c, m


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("case", ["ack", "gap", "post", "delete", "post_same", "delete_same"])
@pytest.mark.parametrize("second", [19, 20, 21])
async def test_direct_registration(tmp_path, monkeypatch, case, second):
    await direct(tmp_path, monkeypatch, case, second)


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("case", ["ack", "post", "delete"])
@pytest.mark.parametrize("stage", ["decision", "decided", "committed", "prepared"])
async def test_direct_boundaries(tmp_path, monkeypatch, case, stage):
    await direct(tmp_path, monkeypatch, case, 20, stage)


async def direct(home, monkeypatch, case, second, stage="insert"):
    a, c, m = await prepare(home, monkeypatch, case)
    ack = case in ("ack", "gap")
    slots = a.kernel.task_slots
    started = a.clock.now()
    history = committed_batches(monkeypatch)
    registration, register, begin = Ledger.register_intents, Ledger._register, Command.begin_commit
    crossed, inside, active, assistants = [], [], [], []
    invoked = len(m.requests)
    other = await run_sync(a.ledger, a.ledger.rows, "intent")

    def advance():
        if case == "gap":
            assert "other" in slots.running and active[0] in slots.pending
            a.clock.advance(7)
            slots.release("other")
            assert active[0] in slots.running
        a.clock.advance(second)
        crossed.append(stage)

    jump = from_owner(advance)

    def observe(db, trace, intents, **kwargs):
        if kwargs.get("reaction") is not None:
            return registration(db, trace, intents, **kwargs)
        active.append(trace)
        try:
            if stage == "prepared":
                jump()
            result = registration(db, trace, intents, **kwargs)
            if stage == "committed":
                assert not db.db.in_transaction
                jump()
            return result
        finally:
            active.pop()

    def inserted(db, row, intents, **kw):
        register(db, row, intents, **kw)
        if active:
            assert db.db.in_transaction and row["trace_id"] == active[0]
            assert bool(row["deadline"]) == (case != "gap")
            inside.extend(i.intent_id for i in intents if db.get("intent", i.intent_id))
            if stage == "insert":
                jump()

    def decide(command, *args, **kw):
        target = bool(active and not crossed)
        if target and stage == "decision":
            jump()
        begin(command, *args, **kw)
        if target and stage == "decided":
            jump()

    context = a._round_context

    async def capture(*args, **kwargs):
        result = await context(*args, **kwargs)
        assistants.append(result[-1])
        return result

    monkeypatch.setattr(a, "_round_context", capture)
    monkeypatch.setattr(Ledger, "register_intents", observe)
    monkeypatch.setattr(Ledger, "_register", inserted)
    monkeypatch.setattr(Command, "begin_commit", decide)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, audits = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        assert crossed == [stage]
        assert row["task_id"] and row["notified"]
        at = started + timedelta(seconds=7 if case == "gap" else 0)
        assert datetime.fromisoformat(row["slot_acquired_at"]) == at
        assert datetime.fromisoformat(row["deadline"]) == at + timedelta(seconds=20)
        assert not slots.running and trace not in a.kernel.image_tasks
        assert a.ledger._owner.status()["finalizers"] == 0
        allowed = second < 20
        kept = allowed or stage in ("decided", "committed")
        if stage != "prepared":
            assert len(inside) == 1
        target = set(inside) if kept else set()
        committed = history.get(trace, {})
        if not allowed:
            assert committed.keys() == target
            assert rows.keys() == target and not attempts
            assert row["exec_status"] == "cancelled"
            assert len(m.requests) - invoked == (1 if ack or case.endswith("_same") else 2)
        else:
            assert row["exec_status"] == "ok"
            assert rows.keys() == committed.keys() and len(rows) == 2
            assert len(attempts) == 2 and all(r["receipt"]["status"] == "sent" for r in attempts)
        if kept:
            key = inside[0]
            assert committed[key]["status"] == "pending" and committed[key]["attempts"] == 0
            assert rows[key]["kind"] == ("reply" if ack else "feed")
            assert rows[key]["status"] == ("sent" if allowed else "failed")
            assert rows[key]["attempts"] == int(allowed)
        if ack:
            assert len(audits) == 1
            assert audits[0]["reason"] == ("sent" if kept else "not_accepted")
            assert audits[0].get("intent_ids", []) == list(target)
            assert ("Checking a fictional picture." in str(assistants[0].messages)) == kept
            invocations = await run_sync(a.ledger, a.ledger.rows, "invocation")
            assert len(invocations) == 1 and invocations[0]["status"] == (
                "ok" if allowed else "cancelled"
            )
            assert len(m.downloads) > 0 if allowed else not m.downloads
        elif case.startswith("delete"):
            assert len(c.deletes) == int(allowed)
            if not allowed:
                for original in other:
                    assert (
                        await run_sync(a.ledger, a.ledger.get, "intent", original["intent_id"])
                        == original
                    )
        else:
            assert len(c.posts) == int(allowed)
    finally:
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("case", ["ack", "post", "delete"])
@pytest.mark.parametrize(
    "fault,mode",
    [(fault, "normal") for fault in ("commit", "rollback", "verify", "second")]
    + [("lost", mode) for mode in LOG_MODES],
)
async def test_direct_storage_failure(tmp_path, monkeypatch, case, fault, mode):
    import sqlite3

    from clytie.kernel.service import ImageSealFailure

    a, c, m = await prepare(tmp_path, monkeypatch, case)
    settle, register, get = a._settle_record, Ledger.register_intents, Ledger.get
    invoked = len(m.requests)
    lost = type("FictionalName", (TimeoutError,), {})("fictional response lost")
    logs = inject_log(monkeypatch, a.log, mode, "task.feedback_failed", "agent.seal_failed")
    failures, statements, denied, entered = [], [], [], []
    history = committed_batches(monkeypatch)
    active = False

    async def observe(*args, **kw):
        try:
            await settle(*args, **kw)
        except ImageSealFailure as exc:
            failures.append(exc.__cause__)

    def authorize(op, name, *_):
        if (op == sqlite3.SQLITE_READ and fault == "verify" and "ROLLBACK" in statements) or (
            op == sqlite3.SQLITE_TRANSACTION
            and (
                name == "COMMIT"
                and fault in ("commit", "second")
                or name == "ROLLBACK"
                and fault == "rollback"
            )
        ):
            denied.append(name)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def verify(db, table, key):
        if active and fault == "verify" and "ROLLBACK" in statements:
            db.db.set_authorizer(authorize)
        return get(db, table, key)

    def inject(db, trace, intents, **kwargs):
        nonlocal active
        if kwargs.get("reaction") is not None:
            return register(db, trace, intents, **kwargs)
        entered.append(trace)
        active = True
        db.db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
        db.db.set_authorizer(authorize)
        try:
            if fault in ("rollback", "verify", "second"):
                db.clock.advance(20)
            result = register(db, trace, intents, **kwargs)
            if fault == "lost":
                raise lost
            return result
        finally:
            active = False
            db.db.set_trace_callback(None)
            db.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            if db.db.in_transaction:
                db.db.rollback()

    monkeypatch.setattr(a, "_settle_record", observe)
    monkeypatch.setattr(Ledger, "register_intents", inject)
    monkeypatch.setattr(Ledger, "get", verify)
    trace = None
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, acks = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        assert entered == [trace]
        assert bool(denied) == (fault != "lost")
        assert len(failures) == 1
        assert len(m.requests) - invoked == (1 if case == "ack" else 2)
        assert not attempts and not row["notified"] and not row["cancelled"]
        assert row["exec_status"] == "running"
        assert (
            len(c.sent) == int(case == "delete")
            and len(getattr(c, "posts", [])) == int(case == "delete")
            and not getattr(c, "deletes", [])
        )
        assert trace in a.kernel.image_tasks and a.kernel.finalizations[trace].failed
        assert not a.kernel.task_slots.running and a.ledger._owner.status()["finalizers"] == 1
        assert rows == history.get(trace, {})
        if fault == "lost":
            assert failures[0] is lost and not denied
            assert len(rows) == 1
            assert [entry["reason"] for entry in acks] == (["sent"] if case == "ack" else [])
        else:
            assert isinstance(failures[0], sqlite3.DatabaseError) and denied
            if fault in ("verify", "second"):
                assert "ROLLBACK" in statements and statements.count("BEGIN") == 2
            assert not rows and not acks
        assert logs == [
            (
                "task.feedback_failed" if case == "ack" else "agent.seal_failed",
                {
                    "trace_id": trace,
                    "operation": "register_intents",
                    "error_type": "TimeoutError" if fault == "lost" else "DatabaseError",
                },
            )
        ]
    finally:
        if pending := a.kernel.finalizations.get(trace):
            await pending.persist(a.ledger.restart)
            pending.failed = False
            pending.release()
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("case", ["queued", "stop", "parent", "release", "ledger"])
async def test_ack_while_grant_changes(tmp_path, monkeypatch, case):
    from clytie.kernel.ledger import ImageTaskWindow
    from clytie.sdk import CancelToken

    a, c, m = await prepare(tmp_path, monkeypatch, "ack")
    kernel = a.kernel
    slots = kernel.task_slots
    old = kernel.image_tasks["other"] = ImageTaskWindow(a.clock, CancelToken(), 20)
    slots.request("other", None, stamp=old.grant)
    history = committed_batches(monkeypatch)
    register = Ledger.register_intents
    begin = Command.begin_commit
    active = []
    observed = []
    start = a.clock.now()

    def change():
        trace = active[0]
        assert trace in slots.pending and not kernel.image_tasks[trace].expired()
        a.clock.advance(42)
        assert old.expired() and not kernel.image_tasks[trace].expired()
        observed.append(kernel.tokens[trace])
        if case == "stop":
            kernel.tokens[trace].cancel("stopped")
            slots.stop_waiters()
        if case == "parent":
            kernel.tokens[trace].cancel("superseded")
        if case == "release":
            slots.release("other")
            assert trace in slots.running
            slots.release(trace)
            a.clock.advance(20)
        if case != "queued":
            slots.release("other")

    jump = from_owner(change)

    def observe(db, trace, intents, **kw):
        if not kw.get("task_ack"):
            return register(db, trace, intents, **kw)
        if case == "ledger":
            with db.transaction():
                row = db.get("record", trace)
                row["cancelled"] = True
                db.put("record", trace, row)
            active.append(trace)
            jump()
        else:
            active.append(trace)
        try:
            return register(db, trace, intents, **kw)
        finally:
            active.pop()

    def decide(command, *args, **kw):
        if active and not observed:
            jump()
        return begin(command, *args, **kw)

    send = c.send

    async def sending(intent, cancel):
        if case == "queued" and not c.sent:
            assert intent.trace_id in slots.pending
            slots.release("other")
        return await send(intent, cancel)

    monkeypatch.setattr(c, "send", sending)
    monkeypatch.setattr(Ledger, "register_intents", observe)
    monkeypatch.setattr(Command, "begin_commit", decide)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, acks = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        (invocation,) = await run_sync(a.ledger, a.ledger.rows, "invocation")
        assert len(observed) == 1 and row["task_id"] and row["notified"]
        assert history.get(trace, {}).keys() == rows.keys()
        assert len(acks) == 1 and not slots.pending and not slots.running
        assert trace not in kernel.image_tasks and a.ledger._owner.status()["finalizers"] == 0
        if case == "queued":
            assert row["exec_status"] == "ok" and invocation["status"] == "ok"
            assert datetime.fromisoformat(row["deadline"]) == start + timedelta(seconds=62)
            assert acks[0]["reason"] == "sent" and len(c.sent) == len(attempts) == len(rows) == 2
        else:
            assert row["exec_status"] == "cancelled" and invocation["status"] == "cancelled"
            assert observed[0].reason == {
                "stop": "stopped",
                "parent": "superseded",
                "release": "deadline",
            }.get(case, "cancelled")
            assert acks[0]["reason"] == "not_accepted" and "intent_ids" not in acks[0]
            assert not rows and not attempts and not c.sent and not m.downloads
            assert len(m.requests) == 1
        m.turns.clear()
        m.turns.append(choose(text="Fictional followup"))
        next_trace = await a.receive(event(a))
        await a.drain()
        assert c.sent[-1].trace_id == next_trace
        assert a.ledger._owner.status()["finalizers"] == 0
    finally:
        slots.release("other")
        kernel.image_tasks.pop("other", None)
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
async def test_closed_search_while_ack_waits(tmp_path, monkeypatch):
    from clytie.kernel.delivery import ConversationDelivery

    a, c, m = await prepare(tmp_path, monkeypatch, "ack")
    kernel = a.kernel
    history = committed_batches(monkeypatch)
    waiting = []

    class CloseBeforeRegistration(asyncio.Lock):
        async def __aenter__(self):
            if not waiting:
                (trace,) = kernel.image_tasks
                waiting.append(trace)
                kernel.tokens[trace].cancel("superseded")
                await kernel.seal(trace, "cancelled", error={"code": "cancelled", "message": ""})
                assert trace not in kernel.image_tasks
            return await super().__aenter__()

    lane = ConversationDelivery()
    lane.register = CloseBeforeRegistration()
    kernel.delivery._conversations["fake", "owner_private"] = lane
    trace = None
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, acks = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        assert waiting == [trace] and row["exec_status"] == "cancelled"
        assert not history.get(trace) and not rows and not attempts
        assert [r["reason"] for r in acks] == ["not_accepted"]
        assert not c.sent and len(m.requests) == 1 and not m.downloads
        (invocation,) = await run_sync(a.ledger, a.ledger.rows, "invocation")
        assert invocation["status"] == "cancelled"
        assert not kernel.task_slots.running and a.ledger._owner.status()["finalizers"] == 0
    finally:
        await a.host.close()


def test_search_grant_is_single_and_consistent():
    from datetime import timezone

    from clytie.kernel.ledger import ImageTaskWindow, LedgerError
    from clytie.sdk import CancelToken
    from clytie.sdk.testing import MockClock

    clock = MockClock()
    window = ImageTaskWindow(clock, CancelToken(), 20)
    clock.advance(7)
    assert not window.expired()
    at = window.grant()
    assert at.tzinfo is not None
    deadline = at.astimezone(timezone.utc) + timedelta(seconds=20)
    clock.advance(19)
    with pytest.raises(RuntimeError, match="duplicate"):
        window.grant()
    assert not window.expired(deadline)
    with pytest.raises(LedgerError, match="inconsistent"):
        window.expired(deadline + timedelta(seconds=1))
    clock.advance(1)
    assert window.expired(deadline)
