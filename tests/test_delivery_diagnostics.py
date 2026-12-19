"""A failed log output cannot change completion or receipt processing."""

import asyncio

import pytest

from clytie.backup.coordination import run_sync
from clytie.plugin_host.support import HostLog

from .log_faults import LOG_MODES, inject_log
from .test_agent import event, finish, make_agent
from .test_kernel_delivery import settle, setup, task_with_intents
from .test_storage_agent import storage  # noqa: F401
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_sharing import choose, photos
from .test_web_task_independent import prepare
from .test_web_task_registration import evidence

COMPLETE = "record.completed"
MISMATCH = "delivery.receipt_mismatch"


@pytest.mark.parametrize("mode", ["normal", "handler_error", "handler_cancel"])
def test_host_log_keeps_validated_entries(monkeypatch, mode):
    log = HostLog()
    attempts = inject_log(monkeypatch, log, mode, "fixture")
    with pytest.raises(ValueError):
        log.info("fixture", value=float("nan"))
    with pytest.raises(TypeError):
        log.info("fixture", value=object())
    assert not attempts and not log.entries
    values = [1]
    log.info("fixture", values=values)
    values.append(2)
    assert attempts == [("fixture", {"values": [1]})]
    assert log.entries == [("info", *attempts[0])]


def instrument(monkeypatch, kernel, channel, mode, mismatch):
    calls, callbacks = [], []
    send, completed = channel.send, kernel.task_completed
    logs = inject_log(monkeypatch, kernel.log, mode, MISMATCH, COMPLETE)

    async def forward(intent, token):
        calls.append(intent.intent_id)
        receipt = await send(intent, token)
        if mismatch and len(calls) == 1:
            return receipt.model_copy(update={"intent_id": "other"})
        return receipt

    async def notify(summary):
        callbacks.append((summary.trace_id, summary.status, summary.error_code))
        if completed:
            await completed(summary)

    monkeypatch.setattr(channel, "send", forward)
    monkeypatch.setattr(kernel, "task_completed", notify)
    return calls, callbacks, logs


async def check(kernel, trace, observations, mismatch, *, failed=False):
    db = kernel.ledger
    calls, callbacks, logs = observations
    row = await run_sync(db, db.get, "record", trace)
    intents, attempts, acks = await run_sync(db, lambda: evidence(db, trace))
    audits = await run_sync(db, db.rows, "audit")
    status = "error" if failed else "ok"
    assert row["notified"] and row["exec_status"] == status
    assert row["delivery_status"] == ("unknown" if mismatch else "sent")
    assert callbacks == [(trace, status, (row["error"] or {}).get("code"))]
    assert [
        (e.name, e.payload["trace_id"], e.payload["status"])
        for e in kernel.events
        if e.name in {"task.completed", "task.failed"}
    ] == [("task.failed" if failed else "task.completed", trace, status)]
    assert [a["intent_id"] for a in attempts] == calls == list(intents)
    for number, attempt in enumerate(attempts):
        key = calls[number]
        assert attempt["n"] == intents[key]["attempts"] == 1
        if mismatch and number == 0:
            assert attempt["status"] == intents[key]["status"] == "unknown"
            assert (
                attempt["receipt"] is None and intents[key]["error"]["code"] == "mismatched_receipt"
            )
        else:
            assert attempt["status"] == intents[key]["status"] == "sent"
            assert attempt["receipt"]["intent_id"] == key
    assert [a["intent_id"] for a in audits if a["kind"] == "mismatched_receipt"] == (
        [calls[0]] if mismatch else []
    )
    assert [name for name, _ in logs] == ([MISMATCH, COMPLETE] if mismatch else [COMPLETE])
    if mismatch:
        assert logs[0][1] == {"intent_id": calls[0], "attempt": 1}
    assert logs[-1][1]["trace_id"] == trace and logs[-1][1]["status"] == status
    return acks


@pytest.mark.parametrize("mode", LOG_MODES)
@pytest.mark.parametrize("mismatch", [False, True])
async def test_ordinary_delivery(tmp_path, monkeypatch, mode, mismatch):
    kernel, channel, _ = setup(tmp_path)
    observations = instrument(monkeypatch, kernel, channel, mode, mismatch)
    try:
        record, _, _ = await task_with_intents(kernel)
        trace = record["trace_id"]
        await kernel.delivery.deliver(trace)
        await settle(kernel)
        await kernel.delivery.deliver(trace)
        assert len(channel.text) == 1
        await check(kernel, trace, observations, mismatch)
    finally:
        kernel.ledger.close()


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize("mode", LOG_MODES)
@pytest.mark.parametrize("outcome", ["sent", "mismatch", "failure"])
async def test_image_delivery(tmp_path, monkeypatch, mode, outcome):
    agent, channel, model = await prepare(tmp_path, monkeypatch, "ack")
    kernel, db = agent.kernel, agent.ledger
    mismatch, failed = outcome == "mismatch", outcome == "failure"
    model.turns[-1] = (
        {"finish": "error", "error": {"code": "invalid_response", "message": ""}}
        if failed
        else choose(1)
    )
    agent.config["replies"] = {"fallback_private": "Fictional notice"}
    observations = instrument(monkeypatch, kernel, channel, mode, mismatch)
    trace = None
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert len(model.requests) == 2
        assert len(channel.sent) == (2 if failed else 3)  # acknowledgement, reply, optional image
        assert len(photos(channel)) == int(not failed)
        (ack,) = await check(kernel, trace, observations, mismatch, failed=failed)
        assert ack["reason"] == "sent" and ack["intent_ids"] == [channel.sent[0].intent_id]
        assert db._owner.status()["finalizers"] == 0
    finally:
        if pending := kernel.finalizations.get(trace):
            await pending.persist(db.restart)
            pending.failed = False
            pending.release()
        await agent.host.close()


@pytest.mark.parametrize("failure", [ValueError(), asyncio.CancelledError()])
async def test_real_callback_failure_propagates(tmp_path, monkeypatch, failure):
    async def fail(summary):
        raise failure

    kernel, _, _ = setup(tmp_path, task_completed=fail)
    logs = inject_log(monkeypatch, kernel.log, "direct_error", COMPLETE)
    try:
        record, _, _ = await task_with_intents(kernel)
        with pytest.raises(type(failure)):
            await kernel.delivery.deliver(record["trace_id"])
        assert len(logs) == 1
    finally:
        await settle(kernel)
        kernel.ledger.close()


@pytest.mark.parametrize("mode", LOG_MODES)
async def test_ordinary_failure_notice(tmp_path, monkeypatch, mode):
    agent, channel, model = await make_agent(
        tmp_path,
        {"finish": "stop", "text": "test"},
        changes={"replies": {"fallback_private": "Fictional notice"}},
    )
    logs = inject_log(monkeypatch, agent.log, mode, "agent.failed")
    outgoing = agent.outgoing

    async def fail(*args, **kwargs):
        if not kwargs.get("fallback"):
            raise ValueError("fictional failure")
        return await outgoing(*args, **kwargs)

    monkeypatch.setattr(agent, "outgoing", fail)
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        row = agent.ledger.get("record", trace)
        assert row["exec_status"] == "error" and row["error"]["code"] == "agent_error"
        assert row["notified"] and row["delivery_status"] == "sent"
        assert len(model.requests) == len(channel.sent) == 1
        assert channel.sent[0].parts[0].text == "Fictional notice"
        assert logs == [("agent.failed", {"trace_id": trace, "code": "agent_error"})]
        assert [r["code"] for r in agent.ledger.rows("audit") if r["kind"] == "agent.failed"] == [
            "agent_error"
        ]
    finally:
        await finish(agent)
