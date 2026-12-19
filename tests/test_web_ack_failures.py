"""An unsent acknowledgement can fail independently of its audit or logger."""

import asyncio

import pytest

from clytie.backup.coordination import run_sync
from clytie.storage.owner import StorageBusy

from .log_faults import LOG_MODES, inject_log
from .test_agent import event
from .test_storage_agent import storage  # noqa: F401
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_sharing import group
from .test_web_task_independent import prepare
from .test_web_task_registration import committed_batches, evidence

pytestmark = pytest.mark.usefixtures("owned_agent")
AUDIT = "task.ack_audit_failed"


@pytest.mark.parametrize("mode", LOG_MODES)
@pytest.mark.parametrize(
    "case,code,notice",
    [
        ("private", "agent_error", True),
        ("group", "agent_error", False),
        ("busy", "storage_busy", False),
        ("warning", "agent_error", True),
        ("fallback", "model_error", False),
        ("wait_cancel", "cancelled", False),
        ("late_failure", "cancelled", False),
        ("command_cancel", "cancelled", False),
    ],
)
async def test_ack_failure_precedence(tmp_path, monkeypatch, case, code, notice, mode):
    agent, channel, model = await prepare(tmp_path, monkeypatch, "ack")
    agent.config["replies"] = {"fallback_private": "Fictional notice"}
    kernel, db = agent.kernel, agent.ledger
    history = committed_batches(monkeypatch)
    event_name = {"warning": "agent.failed", "fallback": "fallback.failed"}.get(case, AUDIT)
    logs = inject_log(monkeypatch, agent.log, mode, event_name)
    primary = {"busy": StorageBusy(), "fallback": TimeoutError()}.get(case, ValueError())
    secondary = type("FictionalPrivateError", (Exception,), {})("synthetic detail")
    audit_fails = case not in ("warning", "fallback", "wait_cancel")
    outgoing, audit, persist = agent.outgoing, agent._audit_unsent_ack, kernel.persist
    accept, settle = kernel._accept_search, agent._settle_record
    writes, errors, settlers = [], [], []

    async def fail(*args, **kwargs):
        if kwargs.get("task_ack"):
            raise primary
        if case == "fallback" and kwargs.get("fallback"):
            raise secondary
        return await outgoing(*args, **kwargs)

    def write(trace, reason):
        writes.append(reason)
        if case == "command_cancel":
            raise asyncio.CancelledError
        if audit_fails:
            raise secondary
        return audit(trace, reason)

    async def submit(trace, function, *args, **kwargs):
        if function is write and case in ("wait_cancel", "late_failure"):
            # Cancel the waiter after submitting, before the shielded command runs.
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
        return await persist(trace, function, *args, **kwargs)

    async def feedback(*args, **kwargs):
        try:
            return await accept(*args, **kwargs)
        except BaseException as exc:
            errors.append(exc)
            raise

    async def observe(*args, **kwargs):
        settlers.append(asyncio.current_task())
        await settle(*args, **kwargs)

    monkeypatch.setattr(agent, "outgoing", fail)
    monkeypatch.setattr(agent, "_audit_unsent_ack", write)
    monkeypatch.setattr(kernel, "persist", submit)
    monkeypatch.setattr(kernel, "_accept_search", feedback)
    monkeypatch.setattr(agent, "_settle_record", observe)
    trace = None
    try:
        trace = await agent.receive(group(agent) if case == "group" else event(agent))
        await agent.drain()
        (settler,) = settlers
        await settler
        record = await run_sync(db, db.get, "record", trace)
        rows, attempts, acks = await run_sync(db, lambda: evidence(db, trace))
        audits = [r for r in await run_sync(db, db.rows, "audit") if r.get("trace_id") == trace]
        (error,) = errors
        if code == "cancelled":
            assert isinstance(error, asyncio.CancelledError) and error.__context__ is primary
            assert record["exec_status"] == "cancelled"
        else:
            assert error is primary and primary.__cause__ is primary.__context__ is None
            assert record["exec_status"] == "error"
        assert record["error"]["code"] == code and record["notified"]
        assert [e.payload["error_code"] for e in kernel.events if e.name == "task.failed"] == [code]
        assert [r["code"] for r in audits if r["kind"] == "agent.failed"] == (
            [] if code == "cancelled" else [code]
        )
        assert writes == ["not_accepted"]
        assert [r["reason"] for r in acks] == ([] if audit_fails else writes)
        assert sum(r["kind"] == "model.usage" for r in audits) == record["model_calls"] == 1
        assert len(model.requests) == 1 and not model.downloads
        assert set(history.get(trace, {})) == set(rows)
        assert len(rows) == len(attempts) == len(channel.sent) == int(notice)
        if notice:
            (intent,) = channel.sent
            assert "Fictional notice" in intent.parts[0].text
            assert attempts[0]["receipt"]["intent_id"] == intent.intent_id
            assert rows[intent.intent_id]["status"] == attempts[0]["receipt"]["status"] == "sent"
        assert db._owner.status()["finalizers"] == int(audit_fails)
        if event_name == AUDIT:
            kind = "CancelledError" if case == "command_cancel" else "other"
            assert logs == (
                [(AUDIT, {"trace_id": trace, "error_type": kind})] if audit_fails else []
            )
        else:
            assert logs == [
                (event_name, {"trace_id": trace, **({"code": code} if case == "warning" else {})})
            ]
    finally:
        if pending := kernel.finalizations.get(trace):
            await pending.persist(db.restart)
            pending.failed = False
            pending.release()
        await agent.host.close()
