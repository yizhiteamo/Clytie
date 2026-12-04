from datetime import timedelta

from clytie.kernel.ledger import Ledger
from clytie.sdk.testing import MockClock
from clytie.sdk.types import Receipt


def test_feed_projection_filters_before_count_and_budget_and_expires_body(tmp_path):
    from clytie.kernel.feed import FeedIntent, recent_feed

    clock = MockClock()
    ledger = Ledger(tmp_path / "ledger.sqlite3", "companion_a", clock)
    for index, visibility in enumerate(["public"] * 6 + ["friends", "self"]):
        trace = ledger.open_record(
            feed={"scene": "public_group", "account": "fake"}, proactive=True
        )["trace_id"]
        intent = FeedIntent(
            intent_id=f"{index:032x}",
            trace_id=trace,
            companion_id="companion_a",
            channel_id="fake",
            visibility=visibility,
            parts=[{"type": "text", "text": f"{visibility}-{index}" + "舟" * 65}],
        )
        ledger.seal(trace, "ok", [intent])
        attempt = ledger.begin_attempt(intent.intent_id)
        receipt = Receipt(
            intent_id=intent.intent_id,
            status="sent",
            platform_message_id=f"post_{index}",
            at=clock.now(),
        )
        ledger.record_receipt(intent.intent_id, attempt, receipt)
        clock.advance(60)
    for private in [False, True]:
        text, refs = recent_feed(ledger, owner_private=private)
        assert len(refs) == 5 and len(text) <= 400
        assert ("friends-6" in text) == private
        assert ("self-7" in text) == private
        assert "public-5" in text and "public-0" not in text
    assert ledger.feed_stats().sent_today == 8
    clock.advance(timedelta(days=1).total_seconds())
    assert ledger.feed_stats().sent_today == 0
    assert ledger.feed_stats().last_sent_at == receipt.at
    ledger.expire_content(1)
    text, refs = recent_feed(ledger, owner_private=True)
    assert len(refs) == 5 and "public-5" not in text and "self-7" not in text
    assert all(row["parts"] is None and row["post_id"] for row in ledger.rows("intent"))
    assert all(row["receipt"]["platform_message_id"] for row in ledger.rows("attempt"))
    ledger.close()


def test_feed_unknown_after_restart_counts_once_and_has_no_delete_number(tmp_path):
    from clytie.kernel.feed import FeedIntent, recent_feed

    clock = MockClock()
    ledger = Ledger(tmp_path / "ledger.sqlite3", "companion_a", clock)
    record = ledger.open_record(
        feed={"scene": "public_group", "account": "fake"},
        proactive=True,
        proactive_plugin="social-feed",
    )
    assert record["conversation_id"] is None and record["requester"] is None
    intent = FeedIntent(
        intent_id="a" * 32,
        trace_id=record["trace_id"],
        companion_id="companion_a",
        channel_id="fake",
        visibility="public",
        parts=[{"type": "text", "text": "fictional"}],
    )
    ledger.seal(record["trace_id"], "ok", [intent])
    ledger.begin_attempt(intent.intent_id)
    ledger.restart()
    assert ledger.feed_stats().sent_today == 1
    assert ledger.feed_result("social-feed", record["trace_id"]).status == "unknown"
    assert ledger.feed_result("another-plugin", record["trace_id"]).status == "not_found"
    assert not recent_feed(ledger, owner_private=True)[1]
    ledger.close()
