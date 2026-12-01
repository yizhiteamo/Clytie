"""B7f：用模拟时钟核对实际模型请求中的聊天记录。"""

import json
import re
from datetime import timedelta, timezone

import pytest

from clytie.agent.judgment import AttentionJudgments
from clytie.sdk.types import Receipt, TextPart

from .test_agent import finish, make_agent
from .test_agent_judgment import ANSWER, FACTS, group, history, text
from .test_private_prompt_order import awaiting_receipt
from .test_prompt_prefix import assert_prefix, split_request


def short_stamps(messages):
    return [re.findall(r"\[\d\d-\d\d \d\d:\d\d\]", text(m)) for m in messages]


async def test_main_and_judge_gap_uses_send_receipt_and_batch_stays_stable(tmp_path, monkeypatch):
    agent, channel, model = await make_agent(tmp_path)
    agent.clock.local_tz = timezone(timedelta(hours=8))
    original_send = channel.send

    async def delayed_receipt(intent, cancel):
        receipt = await original_send(intent, cancel)
        return receipt.model_copy(update={"at": receipt.at + timedelta(minutes=5)})

    try:
        first = group(agent, "fictional first", mention=True)
        # Ordinary incoming uses the receipt by the agent, not the platform's sent_at.
        first = first.model_copy(
            update={
                "message": first.message.model_copy(
                    update={"sent_at": first.received_at - timedelta(days=1)}
                )
            }
        )
        with monkeypatch.context() as patch:
            patch.setattr(channel, "send", delayed_receipt)
            await agent.receive(first)
            await agent.drain()
        agent.clock.advance(599)
        second = group(agent, "fictional second", mention=True)
        model.turns.append({"text": json.dumps(ANSWER), "finish": "stop"})
        await AttentionJudgments(agent).decide(second.conversation, [second], FACTS)
        await agent.receive(second)
        await agent.drain()
        initial, judge, reply = model.requests
        assert_prefix(initial, reply)
        for dialogue in (
            split_request(reply)[0][1:],
            [m for m in judge.messages if m.role in {"user", "assistant"}],
        ):
            assert [m.role for m in dialogue] == ["user", "assistant", "user"]
            assert short_stamps(dialogue) == [["[01-01 08:00]"], ["[01-01 08:05]"], []]
        agent.clock.advance(300)
        await agent.receive(group(agent, "fictional third", mention=True))
        await agent.drain()
        assert_prefix(reply, model.requests[-1])
        assert short_stamps(split_request(model.requests[-1])[0][-1:]) == [["[01-01 08:14]"]]
    finally:
        await finish(agent)


async def test_advancing_history_timestamps_changes_only_new_first(tmp_path):
    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_messages": 4, "history_step": 2}}
    )
    try:
        for marker in ("amber", "blue", "green", "red"):
            history(agent, group(agent, marker))
            agent.clock.advance(60)
        await agent.receive(group(agent, "fictional fifth", mention=True))
        await agent.drain()
        agent.clock.advance(60)
        await agent.receive(group(agent, "fictional sixth", mention=True))
        await agent.drain()
        before, after = [split_request(req)[0][1:] for req in model.requests]
        assert short_stamps(before) == [["[01-01 00:00]"], [], [], [], []]
        assert short_stamps(after) == [["[01-01 00:02]"], [], [], [], []]
        assert "green" in text(before[2]) and "green" in text(after[0])
        assert "red" in text(before[3]) and "red" in text(after[1])
    finally:
        await finish(agent)


async def test_historical_messages_keep_full_time_once_in_reply_and_judgment(tmp_path):
    agent, _, model = await make_agent(tmp_path, {"text": json.dumps(ANSWER), "finish": "stop"})
    try:
        older = group(agent, "fictional earlier")
        agent.clock.advance(600)
        older = older.model_copy(update={"received_at": agent.clock.now()})
        agent.ledger.claim_inbound(older, historical=True)
        agent.ledger.ignore(older.event_id)
        current = group(agent, "fictional current", mention=True)
        await AttentionJudgments(agent).decide(current.conversation, [current], FACTS)
        await agent.receive(current)
        await agent.drain()
        for req in model.requests:
            rows = [m for m in req.messages if m.role == "user"]
            assert text(rows[0]).count("[2000-01-01 00:00:00]") == 1
            assert short_stamps(rows) == [[], ["[01-01 00:10]"]]
    finally:
        await finish(agent)


@pytest.mark.parametrize("legacy", [False, True])
async def test_unknown_outbound_time_uses_attempt_then_late_receipt_or_legacy_intent(
    tmp_path, legacy
):
    agent, _, _ = await make_agent(tmp_path)
    try:
        incoming = group(agent, "fictional first")
        history(agent, incoming)
        agent.clock.advance(300)
        ledger = agent.ledger
        record = ledger.open_record(conversation=incoming.conversation)
        intent = agent.intent(record, [TextPart(text="fictional outgoing")])
        ledger.seal(record["trace_id"], "ok", [intent])
        if legacy:
            row = ledger.get("intent", intent.intent_id)
            with ledger.transaction():
                ledger.put("intent", intent.intent_id, dict(row, status="unknown"))
        else:
            failed = ledger.begin_attempt(intent.intent_id)
            ledger.record_receipt(
                intent.intent_id,
                failed,
                Receipt(intent_id=intent.intent_id, status="failed", at=agent.clock.now()),
                retry=True,
            )
            agent.clock.advance(300)
            n = ledger.begin_attempt(intent.intent_id)
            assert n == 2
            agent.clock.advance(90)
            ledger.restart()

        async def outgoing():
            probe = group(agent, "fictional probe")
            messages = await agent.context.build(
                probe.conversation, probe.message.sender, [probe], "", main_reply=True
            )
            return next(text(m) for m in messages if m.role == "assistant")

        body = await outgoing()
        assert ("[01-01 00:05]" if legacy else "[01-01 00:10]") in body
        assert "[不确定是否发出]" in body
        if not legacy:
            # An older intent with no counter still has its two original attempts.
            original = ledger.get("intent", intent.intent_id)
            with ledger.transaction():
                ledger.put(
                    "intent",
                    intent.intent_id,
                    {k: v for k, v in original.items() if k != "attempts"},
                )
            assert await outgoing() == body
            with ledger.transaction():
                ledger.put("intent", intent.intent_id, original)
            agent.clock.advance(60)
            ledger.record_receipt(
                intent.intent_id,
                n,
                Receipt(intent_id=intent.intent_id, status="sent", at=agent.clock.now()),
            )
            updated = await outgoing()
            assert "[01-01 00:12]" in updated and "[不确定是否发出]" not in updated
            assert updated == await outgoing()
    finally:
        await finish(agent)


async def test_history_preserves_display_order_with_backward_five_minute_gap(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        first = group(agent, "fictional opening")
        history(agent, first)
        mark_sent = awaiting_receipt(agent, first.conversation)
        agent.clock.advance(60)
        history(agent, group(agent, "fictional aside"))
        agent.clock.advance(300)
        mark_sent()
        await agent.receive(group(agent, "fictional current", mention=True))
        await agent.drain()
        dialogue = split_request(model.requests[-1])[0][1:]
        assert [m.role for m in dialogue] == ["user", "assistant", "user", "user"]
        assert short_stamps(dialogue) == [
            ["[01-01 00:00]"],
            ["[01-01 00:06]"],
            ["[01-01 00:01]"],
            ["[01-01 00:06]"],
        ]
    finally:
        await finish(agent)
