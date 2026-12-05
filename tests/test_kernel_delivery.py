"""有限重发、拆分取消、超时 unknown 和迟到收据。"""

import asyncio
from datetime import timedelta

from clytie.sdk.types import DeliveryIntent, Receipt

from .test_kernel_service import Capability, ToolCall, new_record, reply, setup


async def task_with_intents(kernel, *, split=False, spaced=False, product=None):
    r, inv, event = await new_record(kernel)
    await kernel.execute(
        r["trace_id"],
        "echo-tool",
        ToolCall(call_id="call", tool="echo", arguments={}),
        Capability(kernel.clock),
        inv,
    )
    r = kernel.ledger.get("record", r["trace_id"])
    intents = [reply(r) for _ in range(3 if split else 1)]
    if split:
        intents = [
            i.model_copy(
                update={
                    "split": dict(group_id="example", index=n, total=3),
                    "not_before": kernel.clock.now() + timedelta(seconds=n * 3) if spaced else None,
                }
            )
            for n, i in enumerate(intents)
        ]
    if product is not None:
        intents.append(reply(r).model_copy(update={"parts": [product]}))
    await kernel.seal(r["trace_id"], "ok", intents)
    return r, inv, intents


async def settle(kernel):
    await kernel.clock.advance_and_drain(kernel.reactions.interval)
    await kernel.reactions.drain()
    await kernel.bus.drain()


async def test_transient_failures_retry_using_clock_and_stop_after_limit(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    channel.receipts = ["failed", "failed", "sent"]
    r, _, intents = await task_with_intents(kernel)
    task = asyncio.create_task(kernel.delivery.deliver(r["trace_id"]))
    await clock.drain()
    assert len(channel.text) == 1
    await clock.advance_and_drain(2)
    assert len(channel.text) == 2
    await clock.advance_and_drain(5)
    await task
    assert len(channel.text) == 3
    assert kernel.ledger.get("record", r["trace_id"])["delivery_status"] == "sent"
    await settle(kernel)
    kernel.ledger.close()


async def test_unknown_stops_split_without_resend(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    channel.receipts = ["sent", "unknown"]
    r, _, intents = await task_with_intents(kernel, split=True)
    await kernel.delivery.deliver(r["trace_id"])
    assert len(channel.text) == 2
    assert (
        kernel.ledger.get("intent", intents[2].intent_id)["error"]["code"]
        == "skipped_after_unknown"
    )
    await kernel.delivery.deliver(r["trace_id"])
    assert len(channel.text) == 2
    await settle(kernel)
    kernel.ledger.close()


async def test_partially_sent_task_ack_keeps_receipts_on_final_delivery(tmp_path):
    kernel, channel, _ = setup(tmp_path)
    kernel.reactions.enabled = False
    channel.receipts = ["sent", "failed"]
    record, _, intents = await task_with_intents(kernel, split=True)
    trace = record["trace_id"]
    await kernel.delivery.deliver(trace, task_ack=True)
    await kernel.delivery.deliver(trace)
    rows = [kernel.ledger.get("intent", intent.intent_id) for intent in intents]
    assert [row["status"] for row in rows] == ["sent", "failed", "failed"]
    assert [row["attempts"] for row in rows] == [1, 1, 0]
    assert rows[1]["error"]["code"] == "transient"
    assert rows[2]["error"]["code"] == "skipped_after_failure"
    assert len(channel.text) == 2
    await settle(kernel)
    kernel.ledger.close()


async def test_started_group_finishes_after_cancel_and_deadline(tmp_path):
    kernel, channel, clock = setup(tmp_path, max_task_seconds=1)
    channel.receipts = ["sent"] * 3
    r, inv, intents = await task_with_intents(kernel, split=True, spaced=True)
    task = asyncio.create_task(kernel.delivery.deliver(r["trace_id"]))
    await clock.drain()
    assert len(channel.text) == 1
    assert (
        await kernel.cancel("companion_a", inv.actor, r["conversation_id"], task_id=r["task_id"])
        == "cancelled"
    )
    await clock.advance_and_drain(6)
    await task
    assert len(channel.text) == 3
    assert all(kernel.ledger.get("intent", i.intent_id)["status"] == "sent" for i in intents)
    await settle(kernel)
    assert channel.calls[-1].emoji == "✅"
    kernel.ledger.close()


async def test_hanging_send_becomes_unknown_then_late_receipt_only_updates_audit(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    r, _, intents = await task_with_intents(kernel)
    release = asyncio.Event()
    tokens = []

    async def send(intent, cancel):
        tokens.append(cancel)
        await release.wait()
        return Receipt(intent_id=intent.intent_id, status="sent", at=clock.now())

    channel.send = send
    task = asyncio.create_task(kernel.delivery.deliver(r["trace_id"]))
    await clock.advance_and_drain(60)
    assert tokens[0].cancelled
    await clock.advance_and_drain(5)
    await task
    await settle(kernel)
    assert kernel.ledger.get("intent", intents[0].intent_id)["status"] == "unknown"
    event_count = len(kernel.events)
    release.set()
    await clock.drain()
    assert kernel.ledger.get("intent", intents[0].intent_id)["status"] == "sent"
    assert len(kernel.events) == event_count and len(tokens) == 1
    kernel.ledger.close()


async def test_jump_beyond_retry_window_does_not_send_again(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    channel.receipts = ["failed"]
    r, _, intents = await task_with_intents(kernel)
    task = asyncio.create_task(kernel.delivery.deliver(r["trace_id"]))
    await clock.drain()
    clock.advance(61)
    await clock.drain()
    await task
    assert len(channel.text) == 1
    assert kernel.ledger.get("intent", intents[0].intent_id)["error"]["code"] == "transient"
    await settle(kernel)
    kernel.ledger.close()


async def test_asset_rejected_before_attempt_and_mismatched_receipt_warns(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    r, _, _ = await new_record(kernel)
    intent = DeliveryIntent.model_validate(
        {
            **reply(r).model_dump(),
            "parts": [
                {
                    "type": "image",
                    "asset": {
                        "asset_id": "a" * 64,
                        "media_type": "image/png",
                        "size": 10,
                        "origin": "test",
                    },
                }
            ],
        }
    )
    await kernel.seal(r["trace_id"], "ok", [intent])
    await kernel.delivery.deliver(r["trace_id"])
    assert kernel.ledger.get("intent", intent.intent_id)["error"]["code"] == "asset_rejected"
    assert not channel.text and not kernel.ledger.rows("attempt")
    other, _, _ = await new_record(kernel, name="other")
    outgoing = reply(other)

    async def mismatch(intent, cancel):
        return Receipt(intent_id="wrong-intent", status="sent", at=clock.now())

    channel.send = mismatch
    await kernel.seal(other["trace_id"], "ok", [outgoing])
    await kernel.delivery.deliver(other["trace_id"])
    assert kernel.ledger.get("intent", outgoing.intent_id)["status"] == "unknown"
    assert any(e[1] == "delivery.receipt_mismatch" for e in kernel.log.entries)
    await settle(kernel)
    kernel.ledger.close()


async def test_receipt_message_retention_clears_summary_copy_too(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    r, _, intents = await task_with_intents(kernel)

    async def fail(intent, cancel):
        return Receipt(
            intent_id=intent.intent_id,
            status="failed",
            at=clock.now(),
            error={"code": "permanent", "message": "fictional detail"},
        )

    channel.send = fail
    await kernel.delivery.deliver(r["trace_id"])
    await settle(kernel)
    clock.advance(24 * 60 * 60)
    kernel.ledger.expire_content(1)
    row = kernel.ledger.get("intent", intents[0].intent_id)
    assert row["error"] == {"code": "permanent", "message": None}
    attempt = next(
        a for a in kernel.ledger.rows("attempt") if a["intent_id"] == intents[0].intent_id
    )
    assert attempt["receipt"]["error"]["message"] is None
    kernel.ledger.close()


async def test_cancel_during_retry_wait_preserves_last_error(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    channel.receipts = ["failed"]
    r, inv, intents = await task_with_intents(kernel)
    work = asyncio.create_task(kernel.delivery.deliver(r["trace_id"]))
    await clock.drain()
    assert kernel.ledger.get("intent", intents[0].intent_id)["status"] == "retry_wait"
    assert (
        await kernel.cancel("companion_a", inv.actor, r["conversation_id"], task_id=r["task_id"])
        == "cancelled"
    )
    await clock.advance_and_drain(2)
    await work
    row = kernel.ledger.get("intent", intents[0].intent_id)
    assert row["status"] == "failed" and row["error"]["code"] == "transient"
    assert len(channel.text) == 1
    await settle(kernel)
    kernel.ledger.close()


async def test_split_chat_delivery_keeps_task_result_together_and_other_conversation_flows(
    tmp_path,
):
    kernel, channel, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    chat, _, _ = await new_record(kernel)
    task, inv, _ = await new_record(kernel, name="drawing_request")
    await kernel.execute(
        task["trace_id"],
        "echo-tool",
        ToolCall(call_id="draw", tool="echo", arguments={}),
        Capability(clock),
        inv,
    )
    task = kernel.ledger.get("record", task["trace_id"])
    other, _, _ = await new_record(kernel, name="elsewhere", conversation="other_group")
    pieces = [
        reply(chat).model_copy(
            update={
                "split": {"group_id": "fictional_split", "index": i, "total": 3},
                "not_before": clock.now() + timedelta(seconds=i * 2),
            }
        )
        for i in range(3)
    ]
    await kernel.seal(chat["trace_id"], "ok", pieces)
    features = channel.features().model_copy(
        update={
            "media_limits": {"image": {"formats": ["image/png"], "max_bytes": 100}},
        }
    )
    channel.features = lambda: features
    product = DeliveryIntent.model_validate(
        {
            **reply(task).model_dump(),
            "parts": [
                {
                    "type": "image",
                    "asset": {
                        "asset_id": "a" * 64,
                        "size": 10,
                        "origin": "fictional",
                        "media_type": "image/png",
                    },
                }
            ],
        }
    )
    await kernel.seal(task["trace_id"], "ok", [reply(task), product])
    await kernel.seal(other["trace_id"], "ok", [reply(other)])
    channel.receipts = ["sent"] * 6
    first = asyncio.create_task(kernel.delivery.deliver(chat["trace_id"]))
    await clock.drain()
    second = asyncio.create_task(kernel.delivery.deliver(task["trace_id"]))
    await kernel.delivery.deliver(other["trace_id"])
    await clock.drain()
    before = [item.trace_id for item in channel.text]
    await clock.advance_and_drain(2)
    middle = [item.trace_id for item in channel.text]
    await clock.advance_and_drain(2)
    await asyncio.gather(first, second)
    assert before == [chat["trace_id"], other["trace_id"]]
    assert middle == [*before, chat["trace_id"]]
    assert [item.trace_id for item in channel.text] == [
        *middle,
        chat["trace_id"],
        task["trace_id"],
        task["trace_id"],
    ]
    assert channel.text[-1].intent_id == product.intent_id
    kernel.ledger.close()


async def test_task_ack_registers_while_previous_group_sends_then_delivers_before_next_group(
    tmp_path,
):
    kernel, channel, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    first, _, _ = await new_record(kernel)
    ack, _, _ = await new_record(kernel, name="ack")
    last, _, _ = await new_record(kernel, name="last")
    channel.receipts = ["sent"] * 3
    held, release, ack_registered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    send = channel.send

    async def blocked(intent, cancel):
        if intent.trace_id == first["trace_id"]:
            held.set()
            await release.wait()
        return await send(intent, cancel)

    async def register_ack():
        await kernel.persist(
            ack["trace_id"],
            kernel.ledger.register_intents,
            ack["trace_id"],
            [notice],
            task_ack=True,
        )
        ack_registered.set()

    channel.send = blocked
    head, notice, tail = reply(first), reply(ack), reply(last)
    first_send = asyncio.create_task(
        kernel.delivery.deliver(
            first["trace_id"],
            intents=[head],
            register=lambda: kernel.seal(first["trace_id"], "ok", [head]),
        )
    )
    try:
        await held.wait()
        ack_send = asyncio.create_task(
            kernel.delivery.deliver(
                ack["trace_id"],
                intents=[notice],
                register=register_ack,
                task_ack=True,
            )
        )
        await ack_registered.wait()
        last_send = asyncio.create_task(
            kernel.delivery.deliver(
                last["trace_id"],
                intents=[tail],
                register=lambda: kernel.seal(last["trace_id"], "ok", [tail]),
            )
        )
        await clock.drain()
        assert kernel.ledger.get("intent", notice.intent_id)["status"] == "pending"
        assert not channel.text
    finally:
        release.set()
    await asyncio.gather(first_send, ack_send, last_send)
    assert [i.intent_id for i in channel.text] == [head.intent_id, notice.intent_id, tail.intent_id]
    kernel.ledger.close()


async def test_cancel_mid_delivery_finishes_started_split_and_releases_next_reply(tmp_path):
    kernel, channel, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    from clytie.sdk.types import ImagePart

    from .test_agent_asset_groups import asset

    task, inv, parts = await task_with_intents(
        kernel, split=True, spaced=True, product=ImagePart(asset=asset(1))
    )
    chat, _, _ = await new_record(kernel, name="waiting_reply")
    last = reply(chat)
    await kernel.seal(chat["trace_id"], "ok", [last])
    channel.receipts = ["sent"] * 4
    sending = asyncio.create_task(kernel.delivery.deliver(task["trace_id"]))
    await clock.drain()
    waiting = asyncio.create_task(kernel.delivery.deliver(chat["trace_id"]))
    await clock.drain()
    assert [i.intent_id for i in channel.text] == [parts[0].intent_id]
    await kernel.cancel(
        kernel.ledger.companion_id, inv.actor, task["conversation_id"], task_id=task["task_id"]
    )
    await clock.advance_and_drain(6)
    await asyncio.gather(sending, waiting)
    assert [i.intent_id for i in channel.text] == [
        *(i.intent_id for i in parts[:-1]),
        last.intent_id,
    ]
    assert (
        kernel.ledger.get("intent", parts[-1].intent_id)["error"]["code"] == "cancelled_before_send"
    )
    kernel.ledger.close()
