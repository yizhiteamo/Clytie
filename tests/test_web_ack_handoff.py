"""The caller may leave an accepted search while its feedback is still in flight."""

import asyncio

import pytest

from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import ConversationDelivery, OwnedFinalization

from .test_agent import event
from .test_storage_agent import storage  # noqa: F401
from .test_task_ack import assistant_texts
from .test_web_image_revocation import owned_agent  # noqa: F401
from .test_web_sharing import choose, read_page, register_web_models, setup
from .test_web_task_registration import committed_batches, evidence


@pytest.mark.usefixtures("owned_agent")
@pytest.mark.parametrize(
    "stage,cancel_at,resume_at,parent_first",
    [
        ("accepted", 0, 1.5, True),
        ("accepted", 19, 21, True),
        ("before_send", 0, 0.5, False),
        ("before_send", 0, 1, True),
        ("before_send", 0, 1, False),
        ("before_send", 0, 1.5, True),
        ("before_send", 19, 20, True),
        ("before_send", 19, 20, False),
        ("before_send", 19, 21, True),
        ("no_text", 0, 1.5, True),
        ("outbound_blocked", 0, 1.5, True),
        ("lane", 0, 1.5, True),
        ("lane", 19, 21, True),
        ("committed", 0, 1.5, True),
    ],
)
async def test_cancel_during_search_ack(
    tmp_path, monkeypatch, stage, cancel_at, resume_at, parent_first
):
    a, channel, model = await setup(
        tmp_path, monkeypatch, tasks={"default_deadline_seconds": 20, "cancel_grace_seconds": 1}
    )
    await register_web_models(a, model, tmp_path)
    features = channel.features().model_copy(update={"supports_react": False})
    channel.features = lambda: features
    search = read_page(3, image_task=True)
    search["text"] = {"no_text": "NO_REPLY", "outbound_blocked": "tool_call"}.get(
        stage, "Checking the imaginary gallery."
    )
    model.turns.append(search)
    kernel = a.kernel
    history = committed_batches(monkeypatch)
    paused, resume, armed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    snapshots, executors = [], []

    async def checkpoint(name):
        if name == stage and not paused.is_set():
            paused.set()
            await resume.wait()

    context = a._round_context
    request = kernel.reactions.request
    behavior = a.host.behavior
    persist = OwnedFinalization.persist
    sleep = a.clock.sleep

    async def retain(*args, **kwargs):
        result = await context(*args, **kwargs)
        snapshots.append(result[-1])
        return result

    async def reaction(trace, state, **kwargs):
        if state == "accepted":
            executors.append(asyncio.current_task())
            await checkpoint(state)
        return await request(trace, state, **kwargs)

    async def prepare(cid, phase, *args, **kwargs):
        if phase == "after_generation" and stage in ("no_text", "outbound_blocked"):
            await checkpoint(stage)
        elif phase == "before_send":
            await checkpoint(phase)
        return await behavior(cid, phase, *args, **kwargs)

    class RegistrationLock(asyncio.Lock):
        async def __aenter__(self):
            await checkpoint("lane")
            return await super().__aenter__()

    async def write(owner, fn, *args, **kwargs):
        result = await persist(owner, fn, *args, **kwargs)
        if kwargs.get("task_ack"):
            # A real commit, with only the answer to its caller held back.
            await checkpoint("committed")
        return result

    async def clock_sleep(seconds):
        if seconds != kernel.grace or not paused.is_set() or armed.is_set():
            return await sleep(seconds)
        armed.set()
        await sleep(seconds)
        if not parent_first:
            # At equal timestamps let the child finish before dispatching the timer.
            await asyncio.shield(child)

    lane = ConversationDelivery()
    lane.register = RegistrationLock()
    kernel.delivery._conversations["fake", "owner_private"] = lane
    monkeypatch.setattr(a, "_round_context", retain)
    monkeypatch.setattr(kernel.reactions, "request", reaction)
    monkeypatch.setattr(a.host, "behavior", prepare)
    monkeypatch.setattr(OwnedFinalization, "persist", write)
    monkeypatch.setattr(a.clock, "sleep", clock_sleep)
    incoming = event(a)
    lease = None
    try:
        trace = await a.receive(incoming)
        await paused.wait()
        (child,) = executors
        parent = kernel.record_tasks[trace]
        lease = kernel.finalizations[trace]
        token = kernel.tokens[trace]
        record = await run_sync(a.ledger, a.ledger.get, "record", trace)
        assert record["task_id"] and not record["cancelled"]
        a.clock.advance(cancel_at)
        cancel = asyncio.create_task(
            kernel.cancel(a.cid, incoming.message.sender, "owner_private", record["task_id"])
        )
        await armed.wait()
        assert token.reason == "cancelled"
        if parent_first:
            a.clock.advance(kernel.grace)
            assert await cancel == "cancelled"
            await asyncio.gather(parent, return_exceptions=True)
            assert not child.done()
            _, _, earlier = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
            assert assistant_texts(snapshots[0]) == [""]
        a.clock.advance(resume_at - a.clock.monotonic())
        resume.set()
        (result,) = await asyncio.gather(child, return_exceptions=True)
        assert await cancel == "cancelled"
        await a.drain()

        row = await run_sync(a.ledger, a.ledger.get, "record", trace)
        (invocation,) = await run_sync(a.ledger, a.ledger.rows, "invocation")
        rows, attempts, acks = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        assert not isinstance(result, BaseException), repr(result)
        assert row["task_id"] == record["task_id"] and row["notified"]
        assert row["exec_status"] == invocation["status"] == token.reason == "cancelled"
        assert not attempts and not channel.sent and not model.downloads
        assert len(model.requests) == row["model_calls"] == 1
        assert history.get(trace, {}).keys() == rows.keys()
        assert len(acks) == 1, acks
        if parent_first:
            assert earlier == (acks if stage in ("accepted", "committed") else [])
        if stage == "committed":
            (intent_id,) = rows
            assert rows[intent_id]["status"] == "failed"
            assert acks[0]["reason"] == "sent" and acks[0]["intent_ids"] == [intent_id]
            assert assistant_texts(snapshots[0]) == [search["text"]]
        else:
            reason = stage if stage in ("no_text", "outbound_blocked") else "not_accepted"
            assert not rows and acks[0]["reason"] == reason and "intent_ids" not in acks[0]
            assert assistant_texts(snapshots[0]) == [""]
        assert not kernel.task_slots.running and not kernel.task_slots.pending
        assert trace not in kernel.image_tasks and lease.released and not lease.failed
        assert a.ledger._owner.status()["finalizers"] == 0
        model.turns.append(choose(text="Next fictional reply."))
        followup = await a.receive(event(a))
        await a.drain()
        assert len(channel.sent) == 1 and channel.sent[0].trace_id == followup
        assert a.ledger._owner.status()["finalizers"] == 0
    finally:
        resume.set()
        if lease and lease.failed:
            # A regression can strand a real write. Recover only the temporary
            # store after checking the original record, before fixture teardown.
            await lease.persist(a.ledger.restart)
            lease.failed = False
            lease.release()
        await a.host.close()


@pytest.mark.parametrize("audit_fails", [False, True])
@pytest.mark.parametrize("at_lane", [True, False, "cancelled"])
@pytest.mark.usefixtures("owned_agent")
async def test_search_ack_preparation_error(tmp_path, monkeypatch, audit_fails, at_lane):
    search = read_page(3, image_task=True)
    search["text"] = "Checking the imaginary gallery."
    a, channel, model = await setup(
        tmp_path, monkeypatch, search, task_reactions={"enabled": False}
    )
    await register_web_models(a, model, tmp_path)
    a.config["replies"] = {"fallback_private": ""}
    outgoing = a.outgoing
    audit = a._audit_unsent_ack
    writes, settlers = [], []
    settle = a._settle_record

    async def observe(*args, **kwargs):
        settlers.append(asyncio.current_task())
        await settle(*args, **kwargs)

    monkeypatch.setattr(a, "_settle_record", observe)

    async def fail_feedback(*args, **kwargs):
        if kwargs.get("task_ack"):
            raise ValueError("fixture preparation failed")
        return await outgoing(*args, **kwargs)

    def write(trace, reason):
        writes.append(reason)
        if audit_fails:
            raise TimeoutError("fixture audit unavailable")
        return audit(trace, reason)

    if at_lane:

        class Unavailable(asyncio.Lock):
            async def __aenter__(self):
                lane.register = asyncio.Lock()
                if at_lane == "cancelled":
                    # The protected executor itself exits before registration.
                    asyncio.current_task().cancel()
                    await asyncio.Event().wait()
                raise ValueError("fixture lane unavailable")

        lane = ConversationDelivery()
        lane.register = Unavailable()
        a.kernel.delivery._conversations["fake", "owner_private"] = lane
    else:
        monkeypatch.setattr(a, "outgoing", fail_feedback)
    monkeypatch.setattr(a, "_audit_unsent_ack", write)
    trace = None
    try:
        trace = await a.receive(event(a))
        await a.drain()
        # A cancelled queue future leaves sealing to the parent settler.
        (settler,) = settlers
        await settler
        record = await run_sync(a.ledger, a.ledger.get, "record", trace)
        rows, attempts, acks = await run_sync(a.ledger, lambda: evidence(a.ledger, trace))
        assert writes == ["not_accepted"]
        assert [row["reason"] for row in acks] == ([] if audit_fails else writes)
        if at_lane == "cancelled":
            assert record["exec_status"] == "cancelled"
        else:
            assert record["exec_status"] == "error" and record["error"]["code"] == "agent_error"
        assert not rows and not attempts and not channel.sent and not model.downloads
        assert len(model.requests) == 1
        assert a.ledger._owner.status()["finalizers"] == int(audit_fails)
        if audit_fails:
            assert any(
                name == "task.ack_audit_failed" and fields["error_type"] == "TimeoutError"
                for _, name, fields in a.log.entries
            )
    finally:
        if pending := a.kernel.finalizations.get(trace):
            await pending.persist(a.ledger.restart)
            pending.failed = False
            pending.release()
        await a.host.close()


@pytest.mark.parametrize("upgraded", [True, False])
async def test_first_mark_after_another_tool(tmp_path, monkeypatch, upgraded):
    from clytie.sdk.types import ModelTurn

    from .test_agent import finish
    from .test_task_ack import ack_audit, tool_turn

    first = tool_turn(text="") if upgraded else read_page()
    a, channel, model = await setup(tmp_path, monkeypatch, first, task_reactions={"enabled": False})
    timeline = []

    async def next_round(req, token):
        row = a.ledger.get("record", req.trace_id)
        timeline.append(
            (row.get("task_id"), row.get("deadline"), req.trace_id in a.kernel.image_tasks)
        )
        a.clock.advance(2)
        if len(timeline) == 3:
            return ModelTurn(usage={}, **choose(text="Finished."))
        turn = read_page(2 + len(timeline), image_task=True)
        turn["text"] = "First search." if len(timeline) == 1 else "Second search."
        return ModelTurn(usage={}, **turn)

    model.turns.extend([next_round] * 3)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        row = a.ledger.get("record", trace)
        task = row["task_id"], row["deadline"], not upgraded
        assert timeline == [task if upgraded else (None, None, False), task, task]
        assert sum(e["kind"] == "task.slot_acquired" for e in a.ledger.rows("audit")) == 1
        assert row["model_calls"] == len(model.requests) == 4
        assert ack_audit(a, trace) == ["sent"]
        assert assistant_texts(model.requests[-1])[-2:] == ["First search.", ""]
        assert len(channel.sent) == 2 and channel.sent[0].parts[0].text == "First search."
    finally:
        await finish(a)
