"""私聊顺序以首次进入模型请求的批次和可见收据为准。"""

import asyncio

import pytest

from clytie.agent.context import Context
from clytie.agent.policy import text_parts
from clytie.sdk.behavior import Defer, Respond
from clytie.sdk.types import ModelTurn, Receipt, TextPart

from .test_agent import event, finish, make_agent
from .test_agent_prewrite import draft
from .test_prompt_prefix import assert_prefix, ordinary, split_request


def bodies(request):
    prefix, _ = split_request(request)
    return [(m.role, text_parts(m.parts).split("：")[-1]) for m in prefix[1:]]


@pytest.mark.parametrize("two_queued", [False, True])
async def test_private_queued_while_previous_reply_is_running(tmp_path, two_queued):
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(req, token):
        entered.set()
        await release.wait()
        return ModelTurn(text="fictional A reply", finish="stop", usage={})

    agent, _, model = await make_agent(tmp_path, blocked)
    try:
        await agent.receive(event(agent, "fictional A"))
        await entered.wait()
        agent.clock.advance(1)
        await agent.receive(event(agent, "fictional B"))
        if two_queued:
            agent.clock.advance(1)
            queued = event(agent, "fictional C")
            await agent.receive(queued)
            assert agent.ledger.get("inbound", queued.event_id)["state"] == "processing"
        agent.clock.advance(1)
        release.set()
        await agent.drain()
        a, b = model.requests[:2]
        assert_prefix(a, b)
        assert bodies(b)[-1] == ("user", "fictional B")
        assert ("assistant", "fictional A reply") in bodies(b)
        if two_queued:
            c = model.requests[2]
            assert ("user", "fictional C") in bodies(b)
            assert bodies(c)[-1] == ("user", "fictional C")
            b_prefix, _ = split_request(b)
            first_c = next(
                i for i, m in enumerate(b_prefix) if "fictional C" in text_parts(m.parts)
            )
            assert list(c.messages[:first_c]) == b_prefix[:first_c]
        await ordinary(agent, event(agent, "fictional next"))
        next_round = model.requests[-1]
        if two_queued:
            assert list(next_round.messages[: first_c + 1]) == b_prefix[: first_c + 1]
            assert bodies(next_round).count(("user", "fictional C")) == 1
        else:
            assert_prefix(b, next_round)
            assert bodies(next_round)[:3] == [
                ("user", "fictional A"),
                ("assistant", "fictional A reply"),
                ("user", "fictional B"),
            ]
        await ordinary(agent, event(agent, "fictional last"))
        assert_prefix(next_round, model.requests[-1])
    finally:
        release.set()
        await finish(agent)


async def test_private_merged_batch_is_contiguous_after_earlier_receipt(tmp_path, monkeypatch):
    agent, _, model = await make_agent(tmp_path)
    try:
        await ordinary(agent, event(agent, "fictional first"))
        original = agent.host.behavior
        deadline = agent.clock.monotonic() + 3

        async def behavior(cid, phase, inputs, **kwargs):
            if phase == "attention":
                remaining = deadline - agent.clock.monotonic()
                return Defer(seconds=remaining) if remaining > 0 else Respond()
            return await original(cid, phase, inputs, **kwargs)

        monkeypatch.setattr(agent.host, "behavior", behavior)
        await agent.receive(event(agent, "fictional merged one"))
        await agent.clock.advance_and_drain(1)
        await agent.receive(event(agent, "fictional merged two"))
        await agent.clock.advance_and_drain(2)
        await agent.drain()
        await ordinary(agent, event(agent, "fictional next"))
        first, merged, after = model.requests
        assert_prefix(first, merged)
        assert bodies(merged)[-2:] == [
            ("user", "fictional merged one"),
            ("user", "fictional merged two"),
        ]
        assert_prefix(merged, after)
        # Rebuilding just the projector exercises the same fallback as a new process.
        same_ledger = []
        probe = event(agent, "fictional probe")
        for _ in range(2):
            agent.context = Context(agent)
            same_ledger.append(
                await agent.context.build(
                    probe.conversation, probe.message.sender, [probe], "", main_reply=True
                )
            )
        assert same_ledger[0] == same_ledger[1]
        texts = [text_parts(m.parts) for m in same_ledger[0] if m.role in {"user", "assistant"}]
        assert ["fictional merged one" in texts[2], "fictional merged two" in texts[3]] == [
            True,
            True,
        ]
    finally:
        await finish(agent)


def awaiting_receipt(agent, conversation):
    record = agent.ledger.open_record(conversation=conversation)
    intent = agent.intent(record, [TextPart(text="fictional delayed outbound")])
    agent.ledger.seal(record["trace_id"], "ok", [intent])
    attempt = agent.ledger.begin_attempt(intent.intent_id)

    def mark_sent(status="sent", **kwargs):
        agent.ledger.record_receipt(
            intent.intent_id,
            attempt,
            Receipt(intent_id=intent.intent_id, status=status, at=agent.clock.now()),
            **kwargs,
        )

    return mark_sent


async def test_private_restart_uses_execution_and_receipt_times_for_old_rows(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        one = event(agent, "fictional merged one")
        mark_sent = awaiting_receipt(agent, one.conversation)
        agent.ledger.claim_inbound(one)
        agent.clock.advance(1)
        two = event(agent, "fictional merged two")
        agent.ledger.claim_inbound(two)
        record = agent.ledger.open_record(event_id=two.event_id)
        agent.ledger.merge([one.event_id], record["trace_id"])
        agent.clock.advance(1)
        old = event(agent, "fictional legacy")
        agent.ledger.claim_inbound(old)
        legacy = agent.ledger.open_record(event_id=old.event_id)
        agent.ledger.seal(legacy["trace_id"], "ok")
        agent.clock.advance(1)
        mark_sent()
        agent.clock.advance(1)
        with agent.ledger.transaction():
            record["execution_started_at"] = agent.ledger.now()
            agent.ledger.put("record", record["trace_id"], record)
        agent.ledger.seal(record["trace_id"], "ok")

        agent.context = Context(agent)
        await ordinary(agent, event(agent, "fictional after restart"))
        first = model.requests[-1]
        assert bodies(first) == [
            ("user", "fictional legacy"),
            ("assistant", "fictional delayed outbound"),
            ("user", "fictional merged one"),
            ("user", "fictional merged two"),
            ("user", "fictional after restart"),
        ]
        await ordinary(agent, event(agent, "fictional next"))
        assert_prefix(first, model.requests[-1])
    finally:
        await finish(agent)


@pytest.mark.parametrize("prepared", [False, True])
async def test_private_receipt_arrives_after_snapshot_even_at_same_clock_tick(
    tmp_path, monkeypatch, prepared
):
    agent, _, model = await make_agent(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    conversation = event(agent).conversation
    mark_sent = awaiting_receipt(agent, conversation)
    agent.clock.advance(2)
    current = event(agent, "fictional present")

    async def gate(*args):
        entered.set()
        await release.wait()
        return []

    monkeypatch.setattr(agent, "memory_context", gate)
    if prepared:
        original = agent.host.behavior
        deadline = agent.clock.monotonic() + 1

        async def behavior(cid, phase, inputs, **kwargs):
            if phase == "attention" and agent.clock.monotonic() < deadline:
                return Defer(seconds=1, prepare=True)
            return await original(cid, phase, inputs, **kwargs)

        monkeypatch.setattr(agent.host, "behavior", behavior)
    try:
        await agent.receive(current)
        await entered.wait()
        mark_sent()
        release.set()
        if prepared:
            await draft(agent, current).task
            assert not agent.context.private_windows
            await agent.clock.advance_and_drain(1)
        await agent.drain()
        await ordinary(agent, event(agent, "fictional next"))
        first, second = model.requests
        assert bodies(first) == [("user", "fictional present")]
        assert_prefix(first, second)
        assert ("assistant", "fictional delayed outbound") in bodies(second)
        if prepared:
            assert any(a.get("prepared") for a in agent.ledger.rows("audit"))
        agent.context = Context(agent)
        await ordinary(agent, event(agent, "fictional after restart"))
        restarted = model.requests[-1]
        # The unsent intent predates the inbound. Both became visible at the
        # same clock tick, so reconstructing from receipts can realign once.
        assert bodies(restarted)[0] == ("assistant", "[01-01 00:00] fictional delayed outbound")
        await ordinary(agent, event(agent, "fictional after realignment"))
        assert_prefix(restarted, model.requests[-1])
    finally:
        release.set()
        await agent.clock.advance_and_drain(1)
        await finish(agent)


async def test_private_pruned_messages_stay_out_of_observed_order(tmp_path):
    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_messages": 3, "history_step": 2}}
    )
    try:
        for i in range(10):
            await ordinary(agent, event(agent, f"fictional item {i}"))
            assert len(agent.context.private_windows["owner_private"].keys) <= 3
            if i >= 2:
                assert ("user", f"fictional item {i - 2}") not in bodies(model.requests[-1])
        previous = bodies(model.requests[-1])
        assert previous[-1] == ("user", "fictional item 9")
        assert len(previous) <= 4
    finally:
        await finish(agent)


async def test_private_discarded_draft_never_commits_its_order(tmp_path, monkeypatch):
    agent, _, model = await make_agent(tmp_path)
    original = agent.host.behavior

    async def behavior(cid, phase, inputs, **kwargs):
        if phase == "attention":
            delay = 3 - agent.clock.monotonic()
            return Defer(seconds=delay, prepare=True) if delay > 0 else Respond()
        return await original(cid, phase, inputs, **kwargs)

    monkeypatch.setattr(agent.host, "behavior", behavior)
    try:
        one = event(agent, "fictional seed draft")
        await agent.receive(one)
        await draft(agent, one).task
        await agent.clock.advance_and_drain(1)
        two = event(agent, "fictional added line")
        await agent.receive(two)
        await draft(agent, two).task
        assert not agent.context.private_windows
        await agent.clock.advance_and_drain(2)
        await agent.drain()
        assert any(a.get("reason") == "batch_changed" for a in agent.ledger.rows("audit"))
        assert agent.context.private_windows["owner_private"].keys == (one.event_id, two.event_id)
        await ordinary(agent, event(agent, "fictional next"))
        assert len(model.requests) == 3
        assert_prefix(model.requests[1], model.requests[2])
    finally:
        await agent.clock.advance_and_drain(3)
        await finish(agent)


async def test_just_visible_receipt_survives_retired_same_tick_history(tmp_path):
    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_messages": 3, "history_step": 1}}
    )
    try:
        mark_sent = awaiting_receipt(agent, event(agent).conversation)
        agent.clock.advance(1)
        for i in range(4):
            await agent.receive(event(agent, f"fictional prior {i}"))
            await agent.drain()
        mark_sent()
        await ordinary(agent, event(agent, "fictional after receipt"))
        assert ("assistant", "fictional delayed outbound") in bodies(model.requests[-1])
        assert ("user", "fictional prior 0") not in bodies(model.requests[-1])
    finally:
        await finish(agent)


async def test_receipt_visibility_order_advances_only_on_committed_first_visibility(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    conversation = event(agent).conversation
    cid = conversation.conversation_id
    ledger = agent.ledger
    try:
        assert ledger.visible_receipts_since(cid, 0, 2) == (0, set())
        failed = awaiting_receipt(agent, conversation)
        failed("failed")
        publish = awaiting_receipt(agent, conversation)

        def rollback(intent):
            raise RuntimeError("fictional rollback")

        with pytest.raises(RuntimeError, match="fictional rollback"):
            publish(on_confirmed=rollback)
        assert ledger.visible_receipts_since(cid, 0, 2) == (0, set())
        publish("unknown")
        first_revision, first = ledger.visible_receipts_since(cid, 0, 2)
        assert first_revision == 1 and len(first) == 1
        publish("sent")
        assert ledger.visible_receipts_since(cid, 0, 2) == (first_revision, first)
        for _ in range(3):
            awaiting_receipt(agent, conversation)()
        revision, recent = ledger.visible_receipts_since(cid, first_revision, 2)
        assert revision == 4 and len(recent) == 2 and recent.isdisjoint(first)
        assert ledger.visible_receipts_since(cid, revision, 2) == (revision, set())
    finally:
        await finish(agent)
