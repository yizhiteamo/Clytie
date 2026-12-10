"""用已封口的断网记录，验证启动恢复、群聊挑选和正常发送。"""

import asyncio
import sqlite3
from uuid import uuid4

import pytest

from clytie.sdk import CancelToken
from clytie.sdk.types import Actor, ModelTurn

from .test_agent import event, finish, make_agent


@pytest.fixture
async def runtime(tmp_path):
    agent, channel, model = await make_agent(
        tmp_path,
        changes={
            "model_outage": {"retry_backoff_seconds": [], "recheck_minutes": [1, 2]},
            "memory": {"recollect": {"enabled": False}},
            "boundary": {"refusal_threshold": 1},
        },
    )
    try:
        yield agent, channel, model
    finally:
        agent.model_outage.stop()
        if agent.model_outage.worker:
            await agent.model_outage.worker
        await finish(agent)


def missed(agent, actor="member", *, private=False, mention=True):
    message = event(
        agent,
        role="owner" if private else "member",
        actor="owner" if private else actor,
        scene="owner_private" if private else "public_group",
        mention=not private and mention,
    )
    agent.ledger.claim_inbound(message)
    trace = agent.ledger.open_record(event_id=message.event_id)["trace_id"]
    agent.ledger.seal(trace, "error", error={"code": "model_unreachable", "message": ""})
    agent.clock.advance(1)
    return trace


async def first_interval(agent):
    await agent.model_outage.restore()
    await agent.clock.advance_and_drain(60)


async def completed(agent):
    await agent.model_outage.worker
    await agent.drain()


async def test_three_recent_senders_and_ten_addressed_messages(runtime):
    agent, channel, _ = runtime
    omitted = [missed(agent, "member_old"), missed(agent, "member_a")]
    senders = ("member_a", "member_b", "member_c")
    chosen = {actor: [] for actor in senders}
    for index in range(10):
        actor = senders[index % 3]
        chosen[actor].append(missed(agent, actor))
    unaddressed = missed(agent, "member_new", mention=False)

    await first_interval(agent)
    await completed(agent)
    assert len(channel.sent) == 3
    for trace in omitted:
        assert agent.ledger.get("record", trace)["retry_handled_by"] is None
    assert agent.ledger.get("record", unaddressed)["retry_handled_by"] is None
    for actor, originals in chosen.items():
        replacements = {agent.ledger.get("record", t)["retry_handled_by"] for t in originals}
        assert len(replacements) == 1
        record = agent.ledger.get("record", replacements.pop())
        assert record["requester"]["actor_id"] == actor
        assert record["retry_of_trace_ids"] == originals


async def test_unaddressed_group_records_are_skipped_once_with_audit(runtime):
    agent, _, _ = runtime
    ledger = agent.ledger
    traces = [missed(agent, mention=False) for _ in range(2)]
    ledger.db.execute("""
        CREATE TRIGGER stop_skip BEFORE INSERT ON audit
        WHEN json_extract(NEW.data,'$.result')='skipped'
        BEGIN SELECT RAISE(ABORT,'skip audit failed'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="skip audit failed"):
        await agent.model_outage.refresh()
    assert all("retry_handled_by" not in ledger.get("record", trace) for trace in traces)
    ledger.db.execute("DROP TRIGGER stop_skip")

    assert await agent.model_outage.refresh() == []
    assert all(ledger.get("record", trace)["retry_handled_by"] is None for trace in traces)
    assert ledger.outage_reply_inputs(agent.clock.now(), 1, 1) == []
    assert await agent.model_outage.refresh() == []
    skipped = [a for a in ledger.rows("audit") if a["kind"] == "model_outage.re_reply"]
    assert len(skipped) == 1
    assert skipped[0] == {
        "kind": "model_outage.re_reply",
        "at": agent.clock.now().isoformat(),
        "trace_id": None,
        "result": "skipped",
        "count": len(traces),
    }


@pytest.mark.parametrize("respond", [False, True])
async def test_stale_group_rechecks_before_creating_replacement(runtime, respond):
    agent, channel, model = runtime
    trace = missed(agent)
    agent.clock.advance(3601)
    model.turns.append({"finish": "stop", "text": '{"respond":' + str(respond).lower() + "}"})
    await first_interval(agent)
    await completed(agent)
    assert len(model.requests) == 1 + int(respond)
    assert len(channel.sent) == int(respond)
    assert bool(agent.ledger.get("record", trace)["retry_handled_by"]) is respond
    assert (
        sum(
            a["kind"] == "model.usage" and a["purpose"] == "attention"
            for a in agent.ledger.rows("audit")
        )
        == 1
    )


async def test_owner_private_first_and_next_batch_waits_for_current_reply(runtime):
    agent, channel, model = runtime
    group = missed(agent)
    owner = missed(agent, private=True)
    started, allow = asyncio.Event(), asyncio.Event()

    async def blocked(request, token):
        started.set()
        await allow.wait()
        return ModelTurn(finish="stop", text="fictional first reply", usage={})

    model.turns.append(blocked)
    try:
        await first_interval(agent)
        await started.wait()
        assert agent.ledger.get("record", owner)["retry_handled_by"]
        assert "retry_handled_by" not in agent.ledger.get("record", group)
        worker = agent.model_outage.worker
        for _ in range(3):
            agent.model_outage.schedule()
        await agent.clock.drain()
        assert agent.model_outage.worker is worker and len(model.requests) == 1
        before = agent.clock.now()
    finally:
        allow.set()
    await completed(agent)
    assert agent.clock.now() == before
    assert [item.conversation_id for item in channel.sent] == ["owner_private", "test_group"]
    assert agent.ledger.get("record", group)["retry_handled_by"]


@pytest.mark.parametrize("guard", ["silence", "boundary"])
async def test_guard_keeps_record_pending_until_next_interval(runtime, guard):
    agent, channel, model = runtime
    trace = missed(agent)
    if guard == "silence":
        agent.kernel.delivery.silenced = True
    else:
        actor = Actor(actor_id="member", role="member", channel_id="fake")
        await agent.boundary.report(uuid4().hex, actor, "romance", CancelToken())
        assert agent.boundary.paused(actor)
    await first_interval(agent)
    await agent.clock.drain()
    assert not model.requests and not channel.sent
    assert "retry_handled_by" not in agent.ledger.get("record", trace)
    if guard == "silence":
        agent.kernel.delivery.silenced = False
    else:
        await agent.boundary.release(agent.cid, "member")
    await agent.clock.advance_and_drain(60)
    await completed(agent)
    assert len(channel.sent) == 1
