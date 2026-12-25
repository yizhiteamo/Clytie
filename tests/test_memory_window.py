"""乱序收据不能改变窗口前缀；长消息不拆改原文。"""

from datetime import timedelta

from clytie.kernel.ledger import encode
from clytie.memory.window import fresh_rows, latest_activity

from .test_agent import finish, make_agent


async def test_reordered_receipts_do_not_reorder_intent_prefix(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    try:
        ledger = agent.ledger
        at = agent.clock.now()
        with ledger.transaction():
            for index, seconds in enumerate((20, 19, 18, 90)):
                key = f"intent-{index}"
                ledger.put(
                    "intent",
                    key,
                    {
                        "intent_id": key,
                        "conversation_id": "test_group" if index < 3 else "other_group",
                        "attempts": 1,
                        "created_at": (at + timedelta(seconds=index)).isoformat(),
                        "status": "retry_wait" if index == 2 else "sent",
                        "parts": [{"type": "text", "text": "虚构消息"}],
                    },
                )
                ledger.put(
                    "attempt",
                    encode([key, 1]),
                    {
                        "intent_id": key,
                        "n": 1,
                        "started_at": at.isoformat(),
                        "receipt_written_at": (at + timedelta(seconds=seconds)).isoformat(),
                    },
                )
        rows, end = fresh_rows(ledger, {"inbound": 0, "intent": 0}, "test_group")
        assert [r[2] for r in rows] == [1, 2]
        assert latest_activity(ledger, {"inbound": 0, "intent": 0}, "test_group") == at + timedelta(
            seconds=20
        )
        assert end["intent"] == 2

        # 重试不增加 intent 序号。未终结时阻止前缀推进，但仍参与安静判断。
        with ledger.transaction():
            intent = ledger.get("intent", "intent-2")
            intent.update(status="sending", attempts=2)
            ledger.put("intent", "intent-2", intent)
            retry = dict(
                intent_id="intent-2", n=2, started_at=(at + timedelta(seconds=30)).isoformat()
            )
            ledger.put("attempt", encode(["intent-2", 2]), retry)
        assert fresh_rows(ledger, {}, "test_group")[1]["intent"] == 2
        assert latest_activity(ledger, {}, "test_group") == at + timedelta(seconds=30)
        with ledger.transaction():
            retry["receipt_written_at"] = (at + timedelta(seconds=40)).isoformat()
            ledger.put("attempt", encode(["intent-2", 2]), retry)
            ledger.put("intent", "intent-2", dict(intent, status="sent"))
        assert fresh_rows(ledger, {}, "test_group")[1]["intent"] == 3
        assert latest_activity(ledger, {}, "test_group") == at + timedelta(seconds=40)
    finally:
        await finish(agent)
