"""Image search has a record deadline even after the model has returned."""

import asyncio
import sqlite3
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from clytie.agent.routing import error
from clytie.agent.web_sharing import Selection
from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.ledger import ImageTaskWindow, Ledger
from clytie.sdk import CancelToken
from clytie.sdk.types import DeliverySplit, ModelTurn, ToolCall
from clytie.storage.owner import Command

from . import test_kernel_service as tasks
from .log_faults import LOG_MODES, inject_log
from .test_agent import event
from .test_storage_agent import storage  # noqa: F401
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_sharing import choose, group, photos, read_page, register_web_models, setup


async def search(home, monkeypatch, *, result=None):
    agent, channel, model = await setup(
        home,
        monkeypatch,
        read_page(3, image_task=True),
        tasks={"default_deadline_seconds": 20},
        model_outage={"retry_backoff_seconds": [0]},
    )
    await register_web_models(agent, model, home)
    parents = []

    async def reply(request, token):
        parents.append(agent.kernel.tokens[request.trace_id])
        agent.clock.advance(18)
        turn = result or ModelTurn(usage={}, **choose(1, text="Fictional view"))
        return turn.model_copy(
            update={"usage": turn.usage.model_copy(update={"input_tokens": 31, "output_tokens": 4})}
        )

    model.turns.append(reply)
    return agent, channel, model, parents


async def check_accounting(a, trace, *, unresolved=False):
    record = await run_sync(a.ledger, a.ledger.get, "record", trace)
    audits = await run_sync(a.ledger, a.ledger.rows, "audit")
    entries = [d for d in audits if d["trace_id"] == trace and d["kind"] == "model.usage"]
    assert record["model_calls"] == len(entries) == 2
    last = entries[-1]
    assert (last["plugin"], last["timing"], last["duration_ms"]) == (
        "picture-model-0",
        "on_time",
        18 * 1000,
    )
    assert (last["input_tokens"], last["output_tokens"]) == (31, 4)
    assert not a.kernel.task_slots.running and trace not in a.kernel.image_tasks
    assert a.ledger._owner.status()["finalizers"] == int(unresolved)
    return record


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "point,reason",
    [
        ("registered", "deadline"),
        ("aggregated", "deadline"),
        ("decision", "deadline"),
        ("ledger_first", "cancelled"),
        ("parent_first", "superseded"),
        ("decided", None),
        ("committed", None),
    ],
)
async def test_image_task_commit_boundary(tmp_path, monkeypatch, point, reason):
    a, c, m, parents = await search(tmp_path, monkeypatch)
    kernel = a.kernel
    seal, register, aggregate, begin = (
        Ledger.seal,
        Ledger._register,
        Ledger._aggregate,
        Command.begin_commit,
    )
    loop = asyncio.get_running_loop()
    worker = threading.local()
    observed, events = [], []
    emit = kernel.emit

    def notify(kind, *args, **kwargs):
        if kind in ("task.completed", "task.failed"):
            events.append(kind)
        return emit(kind, *args, **kwargs)

    def cross(stage):
        db = getattr(worker, "db", None)
        if not db or stage != point or observed:
            return
        observed.append(db.db.in_transaction)
        done = threading.Event()

        def advance():
            if point == "parent_first":
                parents[0].cancel("superseded")
            a.clock.advance(2)
            done.set()

        loop.call_soon_threadsafe(advance)
        assert done.wait(10)

    def sealing(db, trace, status, *args, **kwargs):
        if status != "ok" or observed:
            return seal(db, trace, status, *args, **kwargs)
        # Even a previous commit in the same owner command must not bypass the check.
        with db.transaction():
            if point == "ledger_first":
                row = db.get("record", trace)
                row["cancelled"] = True
                db.put("record", trace, row)
            db.audit("fixture", trace_id=trace)
        worker.db = db
        try:
            result = seal(db, trace, status, *args, **kwargs)
            cross("committed")
            return result
        finally:
            worker.db = None

    def registering(db, *args, **kwargs):
        register(db, *args, **kwargs)
        cross("registered")

    def aggregating(db, trace):
        aggregate(db, trace)
        cross("aggregated")

    def deciding(command, *args, **kwargs):
        # Both hooks run outside the owner's lock.
        cross("parent_first")
        cross("ledger_first")
        cross("decision")
        begin(command, *args, **kwargs)
        cross("decided")

    monkeypatch.setattr(kernel, "emit", notify)
    monkeypatch.setattr(Ledger, "seal", sealing)
    monkeypatch.setattr(Ledger, "_register", registering)
    monkeypatch.setattr(Ledger, "_aggregate", aggregating)
    monkeypatch.setattr(Command, "begin_commit", deciding)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await check_accounting(a, trace)
        rows = await run_sync(a.ledger, a.ledger.intents, trace)
        business = [i for i in rows if not i["status_reaction"]]
        assert observed == [point != "committed"]
        assert not c.sent
        assert row["notified"] and row["cancelled"] is bool(reason)
        assert [(r["reaction_state"], r["status"]) for r in rows if r["status_reaction"]] == [
            ("accepted", "sent"),
            ("running", "sent"),
            ("failed" if reason else "done", "sent"),
        ]
        if reason:
            assert parents[0].reason == reason
            assert not business and row["exec_status"] == "cancelled"
            assert row["error"]["code"] == "cancelled"
            assert events == ["task.failed"]
        else:
            assert row["exec_status"] == "ok" and row["delivery_status"] == "failed"
            assert any(i.get("web_image_sources") for i in business)
            assert all(i["attempts"] == 0 for i in business)
            assert events == ["task.completed"]
        m.turns.append(choose(text="Another reply"))
        await a.receive(event(a))
        await a.drain()
        assert len(c.sent) == 1 and not photos(c)
        assert len(events) == 1
    finally:
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "outcome,reason",
    [
        ("tools", "deadline"),
        ("retry", "deadline"),
        ("cancelled", "model_cancelled"),
        ("failure", None),
    ],
)
async def test_image_task_after_usage(tmp_path, monkeypatch, outcome, reason):
    turn = {
        "tools": ModelTurn(usage={}, **read_page(4)),
        "retry": error("transient"),
        "cancelled": ModelTurn(finish="cancelled", usage={}),
        "failure": error("invalid_response"),
    }[outcome]
    a, c, m, parents = await search(tmp_path, monkeypatch, result=turn)
    persist = OwnedFinalization.persist
    crossed = []

    async def after(owner, fn, *args, **kw):
        result = await persist(owner, fn, *args, **kw)
        if parents and getattr(fn, "__name__", None) == "audit_on_time_model_result":
            a.clock.advance(2)
            crossed.append(True)
        return result

    monkeypatch.setattr(OwnedFinalization, "persist", after)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await check_accounting(a, trace)
        assert crossed == [True] and len(m.requests) == 2
        assert row["tool_rounds"] == 1 and not photos(c)
        assert parents[0].reason == reason
        assert row["exec_status"] == ("cancelled" if reason else "error")
    finally:
        await a.host.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "failure,mode",
    [(fault, "normal") for fault in ("commit", "rollback", "verify", "cancel_commit")]
    + [("lost_response", mode) for mode in LOG_MODES],
)
@pytest.mark.parametrize("expected", ["ok", "error"])
async def test_image_seal_storage_failure(tmp_path, monkeypatch, failure, expected, mode):
    from clytie.kernel.service import ImageSealFailure

    result = error("invalid_response") if expected == "error" else None
    a, c, _, parents = await search(tmp_path, monkeypatch, result=result)
    a.config["replies"] = {"fallback_private": "Fictional notice"}
    original = Ledger.seal
    calls, transactions, statements, settled = [], [], [], []
    logs = inject_log(monkeypatch, a.log, mode, "agent.seal_failed")
    settle = a._settle_record

    async def observe(*args, **kwargs):
        try:
            await settle(*args, **kwargs)
        except ImageSealFailure as exc:
            settled.append(exc.__cause__)

    def authorize(op, arg, *_):
        if op == sqlite3.SQLITE_READ and failure == "verify" and "ROLLBACK" in statements:
            transactions.append("verify")
            return sqlite3.SQLITE_DENY
        if op == sqlite3.SQLITE_TRANSACTION:
            transactions.append(arg)
            if (failure == "rollback" and arg == "ROLLBACK") or (
                failure in ("commit", "cancel_commit") and arg == "COMMIT"
            ):
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    get = Ledger.get

    def verifying(db, table, key):
        if (
            failure == "verify"
            and "ROLLBACK" in statements
            and not settled
            and "verify" not in transactions
        ):
            # Re-prepare the SELECT instead of reusing the pre-rollback statement.
            db.db.set_authorizer(authorize)
        return get(db, table, key)

    monkeypatch.setattr(Ledger, "get", verifying)

    def inject(db, trace, status, *args, **kwargs):
        calls.append(status)
        if len(calls) > 1:
            return original(db, trace, status, *args, **kwargs)
        if failure in ("rollback", "cancel_commit", "verify"):
            db.clock.advance(2)
        # The authorizer observes statement preparation. The second BEGIN
        # may use a cached statement, so count executions via the trace callback.
        db.db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
        db.db.set_authorizer(authorize)
        try:
            original(db, trace, status, *args, **kwargs)
            raise TimeoutError("fixture: no response")
        finally:
            # Python 3.10 treats None as a callback that denies every statement.
            db.db.set_trace_callback(None)
            db.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            # Reset only the test connection after a deliberately denied rollback.
            if db.db.in_transaction:
                db.db.rollback()

    monkeypatch.setattr(Ledger, "seal", inject)
    monkeypatch.setattr(a, "_settle_record", observe)
    trace = None
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        business = [
            r for r in await run_sync(a.ledger, a.ledger.intents, trace) if not r["status_reaction"]
        ]
        assert calls == [expected] and not c.sent and not row["notified"]
        assert logs == [
            (
                "agent.seal_failed",
                {
                    "trace_id": trace,
                    "operation": "seal",
                    "error_type": "TimeoutError" if failure == "lost_response" else "DatabaseError",
                },
            )
        ]
        assert parents[0].reason is None and not row["cancelled"]
        assert len(settled) == 1
        if failure == "lost_response":
            assert isinstance(settled[0], TimeoutError)
            assert row["exec_status"] == expected and business
            assert all(r["attempts"] == 0 for r in business)
        else:
            assert isinstance(settled[0], sqlite3.DatabaseError)
            assert row["exec_status"] == "running" and not business
            assert {"rollback": "ROLLBACK", "verify": "verify"}.get(
                failure, "COMMIT"
            ) in transactions
            if failure == "cancel_commit":
                assert [op for op in statements if op in {"BEGIN", "ROLLBACK"}][:3] == [
                    "BEGIN",
                    "ROLLBACK",
                    "BEGIN",
                ]
        assert a.kernel.finalizations[trace].failed and not a.kernel.task_slots.running
        assert a.ledger._owner.status()["finalizers"] == 1
    finally:
        # Resolve the injected uncertainty explicitly as a restart before teardown.
        if pending := a.kernel.finalizations.get(trace):
            await pending.persist(a.ledger.restart)
            pending.failed = False
            pending.release()
        await a.host.close()


async def claim_task(kernel):
    db = kernel.ledger
    kernel.reactions.enabled = False
    record, _, _ = await tasks.new_record(kernel)
    trace = record["trace_id"]
    db.claim_invocation(
        trace,
        "fixture",
        ToolCall(call_id="first", tool="lookup", arguments={}),
        "first",
        timeout=20,
        schema={},
    )
    db.acquire_task_slot(trace, kernel.clock.now(), 0)
    return trace


async def test_cancelled_image_seal_keeps_earlier_delivery(tmp_path):
    kernel, channel, clock = tasks.setup(tmp_path)
    db = kernel.ledger
    trace = await claim_task(kernel)
    token = kernel.tokens[trace] = CancelToken()
    kernel.image_tasks[trace] = ImageTaskWindow(clock, token, 20)
    kernel.image_tasks[trace].grant()
    task = db.get("record", trace)
    unknown, pending, discarded = [tasks.reply(task) for _ in range(3)]
    first, last = [
        tasks.reply(task).model_copy(
            update={"split": DeliverySplit(group_id="fixture", index=i, total=2)}
        )
        for i in range(2)
    ]
    channel.receipts = ["unknown", "sent", "sent"]
    db.register_intents(trace, [unknown, first, last, pending])
    assert await kernel.delivery.send_one(unknown.intent_id) == "unknown"
    assert await kernel.delivery.send_one(first.intent_id) == "sent"
    previous = db.rows("attempt")
    assert len(previous) == 2
    clock.advance(20)
    completed = []

    async def finished(summary):
        completed.append(summary.status)

    kernel.task_completed = finished
    try:
        await kernel.delivery.deliver(
            trace, intents=[discarded], register=lambda: kernel.seal(trace, "ok", [discarded])
        )
        assert token.reason == "deadline"
        assert completed == ["cancelled"]
        assert db.get("intent", discarded.intent_id) is None
        assert db.rows("attempt")[:2] == previous
        assert [i.intent_id for i in channel.text] == [
            unknown.intent_id,
            first.intent_id,
            last.intent_id,
        ]
        assert db.get("intent", pending.intent_id)["status"] == "failed"
        assert db.get("intent", pending.intent_id)["attempts"] == 0
        assert db.get("record", trace)["delivery_status"] == "unknown"
    finally:
        db.close()


@pytest.mark.parametrize("case", ["terminal", "ordinary", "empty"])
async def test_image_seal_scope(tmp_path, case):
    kernel, _, clock = tasks.setup(tmp_path)
    db = kernel.ledger
    trace = await claim_task(kernel)
    token = kernel.tokens[trace] = CancelToken()
    if case != "ordinary":
        kernel.image_tasks[trace] = ImageTaskWindow(clock, token, 20)
        kernel.image_tasks[trace].grant()
    if case == "terminal":
        assert db.seal(trace, "denied")
    clock.advance(20)
    try:
        await kernel.seal(trace, "ok")
        row = db.get("record", trace)
        assert (
            row["exec_status"]
            == {"terminal": "denied", "ordinary": "ok", "empty": "cancelled"}[case]
        )
        assert token.cancelled is (case == "empty")
        assert sum(i["kind"] == "late_execution" for i in db.rows("audit")) == int(
            case == "terminal"
        )
    finally:
        db.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "case,mode",
    [(case, "normal") for case in ("before", "over", "text", "group", "tools", "retry")]
    + [(case, mode) for case in ("exact", "superseded", "audit") for mode in LOG_MODES],
)
async def test_record_read_fault_after_model(tmp_path, monkeypatch, case, mode):
    result = {
        "text": ModelTurn(usage={}, **choose(text="Fictional answer")),
        "tools": ModelTurn(usage={}, **read_page(4)),
        "retry": error("transient"),
    }.get(case)
    a, channel, model, parents = await search(tmp_path, monkeypatch, result=result)
    notice = "Fictional fallback"
    a.config["replies"] = {"fallback_private": notice}
    fallback = AsyncMock(wraps=a._finish_failed_reply)
    grant = Mock(side_effect=AssertionError("unexpected image grant"))
    monkeypatch.setattr(a, "_finish_failed_reply", fallback)
    monkeypatch.setattr(Selection, "grant", grant)
    attempt, valid = a._model_attempt, Selection.valid
    faults, claimed, observers = [], [], []
    # Keep one identifiable StoreHandle callback for the record lookup.
    monkeypatch.setattr(a.ledger, "get", a.ledger.get)

    logs = inject_log(monkeypatch, a.log, mode, "agent.failed")
    error_type = (
        type("FictionalName", (Exception,), {}) if case == "exact" else sqlite3.OperationalError
    )
    original = error_type("fictional read failure")
    audit_fault = TimeoutError("fictional audit failure")
    settlers = []

    if case == "audit":
        settle, audit = a._settle_record, Ledger.audit

        async def observe(*args, **kwargs):
            settlers.append(asyncio.current_task())
            return await settle(*args, **kwargs)

        def reject(db, kind, **fields):
            if kind == "agent.failed":
                raise audit_fault
            return audit(db, kind, **fields)

        monkeypatch.setattr(a, "_settle_record", observe)
        monkeypatch.setattr(Ledger, "audit", reject)

    def unreadable():
        faults.append(True)
        raise original

    def arm(owner, trace, target, params):
        caller = asyncio.current_task()
        read = owner.read

        async def once(fn, *args, **kwargs):
            if claimed or asyncio.current_task() is not caller or fn != target or args != params:
                return await read(fn, *args, **kwargs)
            # Claim before submitting either read. The owner has not executed the fault yet.
            claimed.append(trace)
            if case == "superseded":
                parents[0].cancel("superseded")
            observers.append(asyncio.create_task(owner.read(a.ledger.get, "record", trace)))
            return await read(unreadable)

        monkeypatch.setattr(owner, "read", once)

    async def selecting(self, finalization):
        pairs = [(slot.key, slot.asset) for slot in self.slots]
        arm(finalization, self.scope.trace, self.scope.live, (pairs,))
        return await valid(self, finalization)

    async def accounted(*args, **kwargs):
        turn = await attempt(*args, **kwargs)
        if parents and not faults:
            # The final model ran for 18 of the 20 available seconds.
            a.clock.advance({"before": 1, "over": 3}.get(case, 2))
            if case == "before":
                # At 19s selection validation runs in the record task.
                monkeypatch.setattr(Selection, "valid", selecting)
            else:
                # At or after the deadline the model task reads the cancellation state.
                trace = args[0].trace_id
                arm(a.kernel.finalizations[trace], trace, a.ledger.get, ("record", trace))
        return turn

    monkeypatch.setattr(a, "_model_attempt", accounted)
    trace = None
    try:
        trace = await a.receive(group(a) if case == "group" else event(a))
        await a.drain()
        if case == "audit":
            (settler,) = settlers
            with pytest.raises(TimeoutError) as caught:
                await settler
            assert caught.value is audit_fault
            assert audit_fault.__context__.__cause__ is original
            await a.kernel.reactions.drain()
        row = await check_accounting(a, trace, unresolved=case == "audit")
        assert faults == [True] and len(model.requests) == 2 and row["tool_rounds"] == 1
        (observer,) = observers
        assert claimed == [(await observer)["trace_id"]] == [trace]
        assert row["exec_status"] == "error" and row["notified"]
        assert parents[0].reason == ("superseded" if case == "superseded" else None)
        grant.assert_not_called()
        rows = await run_sync(a.ledger, a.ledger.intents, trace)
        assert [(r["reaction_state"], r["status"]) for r in rows if r["status_reaction"]] == [
            ("accepted", "sent"),
            ("running", "sent"),
            ("failed", "sent"),
        ]
        business = [r for r in rows if not r["status_reaction"]]
        if case == "before":
            fallback.assert_awaited_once()
            assert [(r["status"], r["attempts"]) for r in business] == [("sent", 1)]
            assert len(channel.sent) == 1 and notice in channel.sent[0].parts[0].text
        else:
            fallback.assert_not_awaited()
            assert not business and not channel.sent
            assert row["error"]["code"] == (
                "agent_error" if case == "audit" else "storage_read_failed"
            )
            failures = [
                r
                for r in await run_sync(a.ledger, a.ledger.rows, "audit")
                if r["kind"] == "agent.failed" and r["trace_id"] == trace
            ]
            assert [r["code"] for r in failures] == (
                [] if case == "audit" else ["storage_read_failed"]
            )
            assert logs == [
                (
                    "agent.failed",
                    {
                        "trace_id": trace,
                        "code": "storage_read_failed",
                        "error_type": "other" if case == "exact" else "DatabaseError",
                    },
                )
            ]
        if case == "audit":
            assert a.kernel.finalizations[trace].failed
            return
        model.turns.append(choose(text="Next turn"))
        await a.receive(group(a) if case == "group" else event(a))
        await a.drain()
        assert len(channel.sent) == 1 + int(case == "before")
        assert channel.sent[-1].parts[0].text == "Next turn"
        assert a.ledger._owner.status()["finalizers"] == 0
    finally:
        if pending := a.kernel.finalizations.get(trace):
            await pending.persist(a.ledger.restart)
            pending.failed = False
            pending.release()
        await a.host.close()
