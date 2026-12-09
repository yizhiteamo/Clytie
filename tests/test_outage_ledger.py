import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest

from clytie.kernel.ledger import Ledger
from clytie.sdk.testing import MockClock
from clytie.sdk.types import EventEnvelope, Receipt

from .test_kernel_ledger import intent


@pytest.fixture
def ledger(tmp_path):
    value = Ledger(tmp_path / "ledger.db", "companion_a", MockClock())
    try:
        yield value
    finally:
        value.close()


def receive(ledger, *, group=False):
    cid = "test_group" if group else "owner_private"
    key = uuid4().hex
    incoming = EventEnvelope(
        event_id="fake:" + key,
        type="conversation.message",
        companion_id="companion_a",
        channel_id="fake",
        received_at=ledger.clock.now(),
        conversation=dict(
            channel_id="fake",
            conversation_id=cid,
            scene="public_group" if group else "owner_private",
            kind="group" if group else "private",
        ),
        message=dict(
            ref=dict(channel_id="fake", conversation_id=cid, platform_message_id=key),
            sender=dict(channel_id="fake", actor_id="owner", role="owner"),
            sent_at=ledger.clock.now(),
            parts=[{"type": "text", "text": "fictional request"}],
        ),
    )
    ledger.claim_inbound(incoming)
    return incoming.event_id


def fail(ledger, trace):
    ledger.seal(trace, "error", error={"code": "model_unreachable", "message": ""})


def pending(ledger, hours=1):
    return ledger.outage_reply_inputs(ledger.clock.now(), hours, hours)


def test_live_replacement_expires_each_origin_once(ledger):
    old = receive(ledger)
    original = ledger.open_record(event_id=old)["trace_id"]
    merged = receive(ledger)
    ledger.merge([merged], original)
    fail(ledger, original)
    ledger.clock.advance(1800)
    fresh = receive(ledger)
    recent = ledger.open_record(event_id=fresh, retry_of_trace_ids=[original])["trace_id"]
    fail(ledger, recent)
    ledger.clock.advance(1800)
    rows = pending(ledger)
    assert [(trace, row["event_id"]) for trace, row, _, _ in rows] == [(recent, fresh)]
    assert ledger.get("record", original)["retry_handled_by"] is None
    assert len(pending(ledger)) == 1
    ledger.clock.advance(1800)
    assert pending(ledger) == []
    assert ledger.get("record", recent)["retry_handled_by"] is None
    assert pending(ledger) == []
    expired = [a for a in ledger.rows("audit") if a.get("result") == "expired"]
    assert [a["count"] for a in expired] == [2, 1]
    assert all(set(a) == {"kind", "at", "trace_id", "result", "count"} for a in expired)


def test_deep_group_replacement_keeps_inputs_and_safety_belt(ledger):
    first = receive(ledger, group=True)
    merged = receive(ledger, group=True)
    root = ledger.open_record(event_id=first)["trace_id"]
    ledger.merge([merged], root)
    fail(ledger, root)
    previous = root
    for _ in range(3):
        rows = pending(ledger)
        assert {(trace, row["event_id"]) for trace, row, _, _ in rows} == {
            (previous, first),
            (previous, merged),
        }
        replacement = ledger.open_record(event_id=merged, retry_of_trace_ids=[previous])
        assert ledger.source_inbound(replacement)["event_id"] == first
        previous = replacement["trace_id"]
        fail(ledger, previous)
    record = ledger.open_record(event_id=merged, retry_of_trace_ids=[previous])
    reply = intent(ledger, record["trace_id"])
    ledger.seal(record["trace_id"], "ok", [reply])
    attempt = ledger.begin_attempt(reply.intent_id)
    ledger.record_receipt(
        reply.intent_id,
        attempt,
        Receipt(intent_id=reply.intent_id, status="sent", at=ledger.clock.now()),
    )
    from clytie.agent.safety_belt import REPLIES_IN_WINDOW

    assert ledger.db.execute(
        REPLIES_IN_WINDOW,
        {
            "group": "test_group",
            "current": reply.intent_id,
            "cutoff": (ledger.clock.now() - timedelta(minutes=10)).isoformat(),
            "resume": "",
        },
    ).fetchone() == (1, 1)
    assert pending(ledger) == []


def test_network_wait_delivery_failure_is_owned_only_by_model_outage(ledger):
    source = receive(ledger)
    trace = ledger.open_record(event_id=source)["trace_id"]
    notice = intent(ledger, trace)
    ledger.seal(trace, "error", [notice], error={"code": "model_unreachable", "message": ""})
    ledger.fail_intent(notice.intent_id, "transient")
    now = ledger.clock.now()
    assert (
        list(ledger.failed_reply_inputs("fake", "owner_private", now, now + timedelta(seconds=1)))
        == []
    )
    assert [(r[0], r[3]) for r in pending(ledger)] == [(trace, False)]


def test_inherited_expiry_rolls_back_with_audit(ledger):
    source = receive(ledger)
    original = ledger.open_record(event_id=source)["trace_id"]
    fail(ledger, original)
    child = ledger.open_record(event_id=source, retry_of_trace_ids=[original])["trace_id"]
    fail(ledger, child)
    ledger.clock.advance(3600)
    ledger.db.execute("""
        CREATE TRIGGER stop_expiry BEFORE INSERT ON audit
        WHEN json_extract(NEW.data,'$.result')='expired'
        BEGIN SELECT RAISE(ABORT,'expiry audit failed'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="expiry audit failed"):
        pending(ledger)
    assert ledger.get("record", original)["retry_handled_by"] == child
    assert "retry_handled_by" not in ledger.get("record", child)


@pytest.mark.parametrize("status", ["cancelled", "error"])
def test_non_network_failure_does_not_release_sources(ledger, status):
    source = receive(ledger)
    original = ledger.open_record(event_id=source)["trace_id"]
    fail(ledger, original)
    live = receive(ledger)
    replacement = ledger.open_record(event_id=live, retry_of_trace_ids=[original])["trace_id"]
    ledger.seal(replacement, status, error={"code": "model_error", "message": ""})
    assert pending(ledger) == []
    assert ledger.get("record", original)["retry_handled_by"] == replacement


def test_private_and_group_expiry_and_conversation_filter(ledger):
    group, private = receive(ledger, group=True), receive(ledger)
    group_trace = ledger.open_record(event_id=group)["trace_id"]
    private_trace = ledger.open_record(event_id=private)["trace_id"]
    for trace in (group_trace, private_trace):
        fail(ledger, trace)
    ledger.clock.advance(3600)
    now = ledger.clock.now()
    assert ledger.outage_reply_inputs(now, 1, 2, conversation_id="owner_private") == []
    assert [r[0] for r in ledger.outage_reply_inputs(now, 1, 2)] == [group_trace]


@pytest.mark.parametrize("status", ["sent", "unknown"])
def test_b11b_replacement_can_inherit_outage_and_trace_notice(ledger, status):
    source = receive(ledger)
    original = ledger.open_record(event_id=source)["trace_id"]
    unsent = intent(ledger, original)
    ledger.seal(original, "ok", [unsent])
    ledger.fail_intent(unsent.intent_id, "transient")
    missed = ledger.open_record(event_id=source, retry_of_trace_ids=[original])["trace_id"]
    notice = intent(ledger, missed)
    ledger.seal(missed, "error", [notice], error={"code": "model_unreachable", "message": ""})
    number = ledger.begin_attempt(notice.intent_id)
    ledger.record_receipt(
        notice.intent_id,
        number,
        Receipt(intent_id=notice.intent_id, status=status, at=ledger.clock.now()),
    )
    assert [(trace, e["event_id"], sent) for trace, e, _, sent in pending(ledger)] == [
        (missed, source, status == "sent")
    ]


def test_only_addressed_group_messages_count_toward_expiry(ledger):
    included, omitted = receive(ledger, group=True), receive(ledger, group=True)
    record = ledger.open_record(event_id=omitted)
    ledger.merge([included], record["trace_id"])
    fail(ledger, record["trace_id"])

    def addressed(row):
        return row["event_id"] if row["event_id"] == included else None

    def selected():
        return ledger.outage_reply_inputs(ledger.clock.now(), 1, 1, project=addressed)

    assert [r[1] for r in selected()] == [included]
    ledger.clock.advance(3600)
    assert selected() == []
    assert selected() == []
    assert [a["count"] for a in ledger.rows("audit") if a.get("result") == "expired"] == [1]
