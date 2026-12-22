"""补收的离线时序，通过生产入站、账本、上下文与虚构模型核对。"""

import asyncio
import json
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from clytie.agent.policy import text_parts
from clytie.sdk.types import ChannelState, ImagePart, MediaContent
from clytie.supervisor.catch_up import PlatformCatchUp
from clytie.supervisor.companion import Companion

from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import event, finish, make_agent
from .test_agent_placeholders import with_parts
from .test_prompt_prefix import (
    assert_prefix,
    label,
    ordinary,
    split_request,
    target_numbers,
    user_bodies,
)
from .test_vision_image import encoded_image

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


class Harness:
    def __init__(self, companion, channel, model):
        self.companion, self.agent = companion, companion.agent
        self.channel, self.model = channel, model
        self.clock = self.agent.clock
        self.status = "offline"
        self.supported = True
        self.calls, self.history = [], {}
        self.failure = None
        self.block = False
        self.tokens = []
        features = channel.features()
        channel.features = lambda: features.model_copy(update={"supports_history": self.supported})
        channel.state = lambda: ChannelState(status=self.status)
        channel.history = self.read
        self.reset()

    def reset(self):
        self.recovery = PlatformCatchUp(self.companion, "fake", "fake-channel", self.channel)
        self.companion.catch_up = {"fake": self.recovery}

    def switch(self, status):
        self.status = status
        self.recovery.observe()

    async def read(self, cid, *, after, limit, cancel):
        self.calls.append((cid, after, limit, self.clock.monotonic()))
        self.tokens.append(cancel)
        if self.block:
            await cancel.wait()
            cancel.raise_if_cancelled()
        if self.failure:
            raise self.failure
        return [
            e.model_copy(update={"received_at": self.clock.now()})
            for e in self.history.get(cid, [])
            if e.message.sent_at > after
        ][-limit:]

    def seed(self, **options):
        seen = event(self.agent, **options)
        self.agent.ledger.claim_inbound(seen)
        self.agent.ledger.ignore(seen.event_id, "shutting_down")
        return seen

    def audit(self, kind):
        return [
            json.loads(row[0])
            for row in self.agent.ledger.db.execute(
                "SELECT data FROM audit WHERE json_extract(data,'$.kind')=?", (kind,)
            )
        ]

    def failed_reply(self, **options):
        msg = event(self.agent, **options)
        ledger = self.agent.ledger
        ledger.claim_inbound(msg)
        record = ledger.open_record(event_id=msg.event_id)
        trace = record["trace_id"]
        intent = self.agent.intent(record, msg.message.parts)
        ledger.seal(trace, "ok", [intent])
        ledger.fail_intent(intent.intent_id, "transient")
        return msg, trace

    async def tick(self, seconds):
        await self.clock.advance_and_drain(seconds)

    async def stop(self):
        await self.recovery.stop()
        await finish(self.agent)


@pytest.fixture
async def h(tmp_path):
    agent, channel, model = await make_agent(
        tmp_path, changes={"memory": {"recollect": {"enabled": False}}}
    )
    companion = Companion(tmp_path, agent.cid, agent.clock)
    companion.agent = agent
    fixture = Harness(companion, channel, model)
    try:
        yield fixture
    finally:
        await fixture.stop()


async def test_reconnect_anchor_live_dedupe_one_owner_reply_and_restart(h):
    seen = h.seed()
    before = h.clock.now()
    h.clock.local_tz = ZoneInfo("Asia/Shanghai")
    await h.tick(3600)
    old = event(h.agent, "fictional missed")
    await h.tick(3600)
    h.switch("online")
    await h.tick(1)
    live = event(h.agent, "fictional live")
    await h.companion._receive_event(live)
    assert h.agent.ledger.get("inbound", live.event_id)["state"] == "received"
    assert not h.model.requests
    h.history["owner_private"] = [seen, old, live]
    await h.tick(10)
    await h.agent.drain()
    assert h.calls[0][1] == before - timedelta(minutes=5)
    assert len(h.model.requests) == len(h.channel.sent) == 1
    context = "\n".join(text_parts(m.parts) for m in h.model.requests[0].messages)
    assert all(
        phrase in context
        for phrase in (
            "不要用固定的说法",
            "不要编造你当时在做什么",
            "不要逐条回复",
            "09:00:00",
            "fictional missed",
            "fictional live",
        )
    )
    assert h.audit("catch_up.done")[0]["unseen"] == 1
    assert h.agent.ledger.get("inbound", old.event_id)["historical"] is True
    assert "historical" not in h.agent.ledger.get("inbound", live.event_id)
    assert h.agent.ledger.get("inbound", seen.event_id)["reason"] == "shutting_down"
    await h.tick(61)
    for restart in (False, True):
        h.switch("offline")
        await h.tick(2)
        if restart:
            await h.recovery.stop()
            h.reset()
        h.switch("online")
        await h.tick(11)
        await h.agent.drain()
        assert len(h.channel.sent) == 1


async def test_first_conversation_and_flicker_release_live_without_reading(h):
    h.switch("online")
    await h.tick(1)
    await h.companion._receive_event(event(h.agent))
    assert not h.model.requests
    h.switch("offline")
    await h.tick(0)
    await h.agent.drain()
    assert len(h.channel.sent) == 1
    assert not h.calls
    await h.tick(1)
    h.switch("online")
    await h.tick(11)
    assert [cid for cid, *_ in h.calls] == ["owner_private"]
    h.switch("offline")
    h.switch("online")
    await h.tick(11)
    assert len(h.calls) == 1


async def test_unsupported_never_waits_or_reads(h):
    h.supported = False
    h.switch("online")
    await h.companion._receive_event(event(h.agent))
    await h.agent.drain()
    assert len(h.channel.sent) == 1
    assert not h.calls


async def test_failed_lookup_preserves_live_intake_without_platform_history(h, monkeypatch):
    h.supported = False

    def unavailable(*args):
        raise RuntimeError("fictional lookup failure")

    monkeypatch.setattr(h.recovery, "failed_replies", unavailable)
    h.switch("online")
    await h.companion._receive_event(event(h.agent))
    await h.agent.drain()
    assert len(h.channel.sent) == 1 and not h.calls
    assert h.recovery.failed == 1
    assert "fictional lookup failure" not in str(h.companion.log.entries)


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("supports_history", [False, True])
async def test_owner_failed_replies_merge_and_mark_all(h, count, supports_history):
    h.supported = supports_history
    originals = [h.failed_reply(text=f"fictional unsent {i}") for i in range(count)]
    ledger = h.agent.ledger
    before = [ledger.get("inbound", msg.event_id) for msg, _ in originals]
    h.clock.advance(1)
    if supports_history:
        h.history["owner_private"] = [event(h.agent, "fictional history")]
    h.switch("online")
    await h.companion._receive_event(event(h.agent, "fictional live"))
    assert not h.model.requests
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.model.requests) == len(h.channel.sent) == 1
    record = ledger.rows("record")[-1]
    assert record["retry_of_trace_ids"] == [trace for _, trace in originals]
    assert all(
        ledger.get("record", trace)["retry_handled_by"] == record["trace_id"]
        for _, trace in originals
    )
    assert before == [ledger.get("inbound", msg.event_id) for msg, _ in originals]
    context = str(h.model.requests[0].messages)
    assert "当时没发出去" in context and "fictional live" in context
    assert all(f"fictional unsent {i}" in context for i in range(count))
    if supports_history:
        assert "fictional history" in context
    assert h.audit("catch_up.done")[0]["failed_replies"] == count


async def test_stale_group_skip_marks_original_across_restart(h):
    msg, trace = h.failed_reply(scene="public_group", mention=True)
    h.model.turns.append({"text": '{"respond":false}', "finish": "stop"})
    await h.tick(3601)
    unseen = event(h.agent, scene="public_group", mention=True)
    h.history["test_group"] = [unseen]
    await h.tick(3601)
    ledger = h.agent.ledger
    before = ledger.get("inbound", msg.event_id)
    for _ in range(2):
        h.reset()
        h.switch("online")
        await h.tick(12)
        await h.recovery.cycle
        await h.agent.drain()
        assert ledger.get("record", trace)["retry_handled_by"] is None
        assert ledger.get("inbound", unseen.event_id)["reason"] == "catch_up"
        assert ledger.get("inbound", msg.event_id) == before
        assert len(h.model.requests) == 1 and not h.channel.sent
        assert len(ledger.rows("record")) == 1


@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "unknown",
        "permanent",
        "not_sent_before_restart",
        "interrupted",
        "invocation",
        "unaddressed",
        "expired",
        "disabled",
        "proactive",
        "replacement",
    ],
)
async def test_failed_reply_exclusions(h, case):
    ledger = h.agent.ledger
    _, trace = h.failed_reply(scene="public_group", mention=case != "unaddressed")
    record = ledger.get("record", trace)
    intent = ledger.intents(trace)[0]
    with ledger.transaction():
        if case in {"partial", "unknown"}:
            other = dict(
                intent,
                intent_id="fictional_second",
                status="sent" if case == "partial" else "unknown",
            )
            ledger.put("intent", other["intent_id"], other)
            ledger._aggregate(trace)
        elif case in {"permanent", "not_sent_before_restart"}:
            intent["error"]["code"] = case
            ledger.put("intent", intent["intent_id"], intent)
        elif case == "invocation":
            ledger.put("invocation", "fictional_call", {"trace_id": trace})
        elif case == "replacement":
            record["retry_of_trace_ids"] = ["fictional_original"]
        elif case == "proactive":
            record["proactive"] = True
        elif case == "interrupted":
            record["exec_status"] = case
        if case not in {"partial", "unknown"}:
            ledger.put("record", trace, record)
    h.clock.advance(24 * 3600 + 1 if case == "expired" else 1)
    h.recovery.settings["failed_replies"] = case != "disabled"
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert not h.model.requests and len(ledger.rows("record")) == 1
    assert "retry_handled_by" not in ledger.get("record", trace)


@pytest.mark.parametrize(
    "answer, expected",
    [
        ('{"respond":true,"calling_me":true}', True),
        ('{"respond":true,"calling_me":false}', False),
        ('{"respond":true}', False),
        ("invalid", False),
        ("timeout", False),
    ],
)
async def test_stale_named_history_uses_one_judgment(h, answer, expected):
    from clytie.sdk.behavior import Respond

    h.seed(scene="public_group")
    await h.tick(1)
    named = event(h.agent, "fictional_internal", scene="public_group")
    await h.tick(3601)
    later = event(h.agent, "fictional later topic", scene="public_group", role="member")
    h.history["test_group"] = [named, later]

    async def delayed(request, cancel):
        await cancel.wait()
        cancel.raise_if_cancelled()

    h.model.turns.append(delayed if answer == "timeout" else {"text": answer, "finish": "stop"})
    behavior = h.agent.host.behavior

    async def attention(cid, point, arg, **kwargs):
        if point == "attention":
            assert arg[2].calling_me is True
            return Respond()
        return await behavior(cid, point, arg, **kwargs)

    h.agent.host.behavior = attention
    h.switch("online")
    await h.tick(12)
    if answer == "timeout":
        await h.tick(21)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.model.requests) == 1 + int(expected)
    assert len(h.channel.sent) == int(expected)
    assert "fictional later topic" in str(h.model.requests[0].messages)
    audit = h.audit("catch_up.done")[-1]
    assert (audit["stale_judged"], audit["stale_respond"]) == (1, int(expected))
    assert "fictional" not in str(audit)
    if not expected:
        assert h.agent.ledger.get("inbound", named.event_id)["reason"] == "catch_up"


async def test_failed_replacement_is_not_retried_after_restart(h):
    from clytie.sdk.types import Receipt

    _, trace = h.failed_reply()
    ledger = h.agent.ledger
    h.agent.kernel.delivery.max_attempts = 1

    async def failed_send(intent, cancel):
        return Receipt(
            intent_id=intent.intent_id,
            status="failed",
            at=h.clock.now(),
            error={"code": "transient", "message": ""},
        )

    h.channel.send = failed_send
    h.clock.advance(1)
    h.switch("online")
    await h.companion._receive_event(event(h.agent))
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    replacement = ledger.get("record", trace)["retry_handled_by"]
    assert ledger.get("record", replacement)["delivery_status"] == "failed"
    h.reset()
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert len(h.model.requests) == 1 and len(ledger.rows("record")) == 2


async def test_settle_includes_last_failed_intent_and_original_merged_input(h):
    ledger = h.agent.ledger
    earlier = event(h.agent, "fictional first input")
    ledger.claim_inbound(earlier)
    later = event(h.agent, "fictional last input")
    ledger.claim_inbound(later)
    record = ledger.open_record(event_id=later.event_id)
    trace = record["trace_id"]
    ledger.merge([earlier.event_id], trace)
    intent = h.agent.intent(record, later.message.parts)
    ledger.seal(trace, "ok", [intent])
    h.clock.advance(1)
    h.switch("online")
    await h.tick(1)
    ledger.fail_intent(intent.intent_id, "transient")
    await h.tick(11)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.model.requests) == 1
    text = str(h.model.requests[0].messages)
    assert "fictional first input" in text and "fictional last input" in text
    assert ledger.get("inbound", earlier.event_id)["merged_into"] == trace
    assert ledger.rows("record")[-1]["retry_of_trace_ids"] == [trace]


async def test_failed_replacement_insert_rolls_back_all_marks(h):
    originals = [h.failed_reply() for _ in range(2)]
    db = h.agent.ledger.db
    db.execute("""CREATE TEMP TRIGGER reject_retry BEFORE INSERT ON record
                  WHEN json_type(NEW.data,'$.retry_of_trace_ids')='array'
                  BEGIN SELECT RAISE(ABORT,'fictional write failure'); END""")
    await h.tick(1)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert len(h.agent.ledger.rows("record")) == 2
    assert all(
        "retry_handled_by" not in h.agent.ledger.get("record", trace) for _, trace in originals
    )
    assert any(kind == "catch_up.inbound_failed" for _, kind, _ in h.agent.log.entries)
    db.execute("DROP TRIGGER reject_retry")
    h.reset()
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.agent.ledger.rows("record")) == 3


async def test_failed_reply_joins_queued_live_reply_and_keeps_its_original_source(h):
    from clytie.sdk.types import ModelTurn

    old, original = h.failed_reply(text="fictional missed reply")
    writing, release = asyncio.Event(), asyncio.Event()

    async def first(request, token):
        writing.set()
        await release.wait()
        return ModelTurn(text="fictional occupying reply", finish="stop", usage={})

    h.model.turns.append(first)
    h.clock.advance(1)
    try:
        await h.agent.receive(event(h.agent, "fictional current question"))
        await writing.wait()
        live = event(h.agent, "fictional live detail")
        trace = await h.agent.receive(live)
        h.switch("online")
        await h.tick(12)
        await h.recovery.cycle
        ledger = h.agent.ledger
        assert ledger.get("record", trace)["retry_of_trace_ids"] == [original]
        assert ledger.get("record", original)["retry_handled_by"] == trace
        assert ledger.get("record", original)["source_event_id"] == old.event_id
        assert ledger.get("record", trace)["source_event_id"] == live.event_id
        assert not ledger.get("inbound", old.event_id).get("merged_into")
        release.set()
        await h.agent.drain()
        assert len(h.model.requests) == 2
        rendered = str(h.model.requests[-1].messages)
        assert "fictional missed reply" in rendered and "fictional live detail" in rendered
        assert "你之前想回这些消息" in rendered
    finally:
        release.set()


async def test_group_skip_rolls_back_marks_if_history_write_fails(h):
    import sqlite3

    ledger = h.agent.ledger
    originals = [h.failed_reply(scene="public_group", mention=True)[1] for _ in range(2)]
    fresh = event(h.agent, scene="public_group", mention=True)
    ledger.claim_inbound(fresh)
    ledger.db.execute("""CREATE TEMP TRIGGER reject_history BEFORE UPDATE ON inbound
                         BEGIN SELECT RAISE(ABORT,'fictional write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.skip_catch_up([fresh.event_id], originals)
    assert all("retry_handled_by" not in ledger.get("record", t) for t in originals)
    assert ledger.get("inbound", fresh.event_id)["state"] == "received"


async def test_overlapping_recoveries_cannot_overwrite_a_mark(h):
    ledger = h.agent.ledger
    first, original = h.failed_reply()
    second, other = h.failed_reply()
    # Both snapshots were taken before either writer committed.
    record = ledger.open_record(event_id=first.event_id, retry_of_trace_ids=[original])
    assert (
        ledger.open_record(event_id=second.event_id, retry_of_trace_ids=[other, original]) is None
    )
    assert "retry_handled_by" not in ledger.get("record", other)
    ledger.skip_catch_up([], [other, original])
    assert ledger.get("record", other)["retry_handled_by"] is None
    assert ledger.get("record", original)["retry_handled_by"] == record["trace_id"]
    assert len(ledger.rows("record")) == 3


async def test_failed_group_replies_share_three_speaker_limit_and_safety_belt(h):
    ledger = h.agent.ledger
    traces = []
    for i in range(4):
        traces.append(
            h.failed_reply(scene="public_group", mention=True, role="member", actor=f"member_{i}")[
                1
            ]
        )
        h.clock.advance(1)
    h.agent.safety_belt.settings["replies"] = 3
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert ledger.get("record", traces[0])["retry_handled_by"] is None
    for trace in traces[1:]:
        new = ledger.get("record", trace)["retry_handled_by"]
        assert ledger.get("record", new)["retry_of_trace_ids"] == [trace]
    assert h.agent.safety_belt.paused("test_group")
    assert h.audit("catch_up.done")[-1]["stale_judged"] == 0


async def test_recovery_reaction_only_is_atomic_for_owner_batch(h, monkeypatch):
    from clytie.sdk.behavior import ReactOnly

    h.recovery.settings["request_interval_seconds"] = 0
    originals = [h.failed_reply()[1] for _ in range(2)]
    behavior = h.agent.host.behavior

    async def opinions(cid, point, arg, **kwargs):
        if point == "before_attention":
            return ReactOnly(emoji="👌")
        return await behavior(cid, point, arg, **kwargs)

    monkeypatch.setattr(h.agent.host, "behavior", opinions)
    h.clock.advance(1)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert not h.model.requests and len(h.channel.reacts) == 1
    record = h.agent.ledger.rows("record")[-1]
    assert record["retry_of_trace_ids"] == originals
    assert all(
        h.agent.ledger.get("record", t)["retry_handled_by"] == record["trace_id"] for t in originals
    )


@pytest.mark.parametrize("reaction_first", [False, True])
async def test_owner_mixed_reaction_replies_to_whole_batch(h, monkeypatch, reaction_first):
    from clytie.sdk.behavior import ReactOnly

    h.recovery.settings["request_interval_seconds"] = 0
    original, trace = h.failed_reply(text="fictional missed question")
    h.clock.advance(1)
    live = event(h.agent, "fictional live message")
    reaction_id = original.event_id if reaction_first else live.event_id
    behavior = h.agent.host.behavior

    async def opinions(cid, point, arg, **kwargs):
        if point == "before_attention" and arg[0].event_id == reaction_id:
            return ReactOnly(emoji="👌")
        return await behavior(cid, point, arg, **kwargs)

    monkeypatch.setattr(h.agent.host, "behavior", opinions)
    h.switch("online")
    await h.companion._receive_event(live)
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.model.requests) == len(h.channel.sent) == 1 and not h.channel.reacts
    context = str(h.model.requests[0].messages)
    assert "fictional missed question" in context and "fictional live message" in context
    reply = h.channel.sent[0].trace_id
    assert h.agent.ledger.get("record", trace)["retry_handled_by"] == reply
    assert h.agent.ledger.get("record", reply)["retry_of_trace_ids"] == [trace]


async def test_stale_group_mixed_reaction_replies_after_judgment(h, monkeypatch):
    from clytie.sdk.behavior import ReactOnly

    h.seed(scene="public_group")
    h.clock.advance(1)
    group = [
        event(h.agent, text, scene="public_group", mention=True)
        for text in ("fictional group question", "fictional group followup")
    ]
    h.history["test_group"] = group
    h.clock.advance(3601)
    h.model.turns.append({"text": '{"respond":true}', "finish": "stop"})
    behavior = h.agent.host.behavior

    async def opinions(cid, point, arg, **kwargs):
        if point == "before_attention" and arg[0].event_id == group[-1].event_id:
            return ReactOnly(emoji="👌")
        return await behavior(cid, point, arg, **kwargs)

    monkeypatch.setattr(h.agent.host, "behavior", opinions)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.model.requests) == 2 and len(h.channel.sent) == 1 and not h.channel.reacts
    assert h.audit("catch_up.done")[-1]["stale_respond"] == 1
    context = str(h.model.requests[-1].messages)
    assert "fictional group question" in context and "fictional group followup" in context


async def test_proactive_without_channel_state_is_accepted(h, monkeypatch):
    monkeypatch.delattr(h.channel, "state")
    monkeypatch.delattr(type(h.channel), "state")
    assert not hasattr(h.channel, "state")
    result = await h.agent.submit("owner_private", reason="scheduled", topic="fictional")
    assert result.status == "accepted"
    await h.agent.drain()
    assert len(h.channel.sent) == 1 and not h.audit("proactive.busy")


@pytest.mark.parametrize("status", ["offline", "connecting", "auth_invalid"])
@pytest.mark.parametrize("direct", [False, True])
async def test_offline_proactive_is_busy_before_writing(h, direct, status):
    h.status = status
    content = {"parts": [ImagePart(raw_ref="fictional")]} if direct else {"topic": "fictional"}
    result = await h.agent.submit("owner_private", reason="scheduled", **content)
    assert result.status == "busy"
    assert not h.agent.ledger.rows("record") and not h.model.requests
    assert h.audit("proactive.busy")[-1]["reason"] == "platform_offline"
    h.status = "online"
    assert (
        await h.agent.submit("owner_private", reason="scheduled", **content)
    ).status == "accepted"


async def test_private_history_containing_only_live_duplicates_replies_once(h):
    h.seed()
    h.clock.advance(1)
    h.switch("online")
    first, second = event(h.agent), event(h.agent)
    for msg in [first, second]:
        await h.companion._receive_event(msg)
    h.history["owner_private"] = [first, second]
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert h.audit("catch_up.done")[0]["unseen"] == 0
    assert len(h.channel.sent) == 1


async def test_no_anchor_and_clamped_lookback(h):
    h.seed()
    h.clock.advance(48 * 3600)
    h.switch("online")
    await h.tick(11)
    assert len(h.calls) == 1
    cid, after, limit, _ = h.calls[0]
    assert (cid, limit) == ("owner_private", 50)
    assert after == h.clock.now() - timedelta(hours=24, seconds=1)


@pytest.mark.parametrize(
    "interruption", ["flicker", "failed", "empty_timeout", "disconnect", "cooldown"]
)
async def test_incomplete_recovery_reuses_original_anchor(h, interruption):
    seed = h.seed()
    await h.tick(7200)
    if interruption == "cooldown":
        h.switch("online")
        await h.tick(12)
        await h.recovery.cycle
        h.switch("offline")
    await h.tick(1)
    missed = event(h.agent, "fictional missed during outage")
    h.history["owner_private"] = [missed]
    await h.tick(1)
    h.switch("online")
    await h.tick(1)
    live = event(h.agent, "fictional live after reconnect")
    await h.companion._receive_event(live)
    if interruption == "failed":
        h.failure = RuntimeError("fictional failure")
    h.block = interruption in ("empty_timeout", "disconnect")
    await h.tick(4 if interruption == "flicker" else 10)
    if interruption == "empty_timeout":
        await h.tick(30)
    h.switch("offline")
    await h.tick(1)
    await h.agent.drain()
    assert h.agent.ledger.get("inbound", missed.event_id) is None
    if interruption == "cooldown":
        assert len(h.calls) == 1
        await h.tick(60)
    h.failure, h.block = None, False
    previous = len(h.calls)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.calls) == previous + 1
    assert h.calls[-1][1] == seed.message.sent_at - timedelta(minutes=5)
    assert h.agent.ledger.get("inbound", missed.event_id)["state"] == "processing"
    # After successful processing the next recovery uses its own boundary.
    await h.tick(6 * 60)
    newest = event(h.agent)
    await h.companion._receive_event(newest)
    h.switch("offline")
    await h.tick(61)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert h.calls[-1][1] == newest.message.sent_at - timedelta(minutes=5)


@pytest.mark.parametrize("first_use", [True, False])
async def test_first_use_and_unsupported_do_not_pin_recovery(h, first_use):
    if not first_use:
        h.seed()
        h.supported = False
    await h.tick(7200)
    h.switch("online")
    await h.tick(1)
    live = event(h.agent)
    await h.companion._receive_event(live)
    h.switch("offline")
    await h.tick(1)
    h.supported = True
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert len(h.calls) == 1
    assert h.calls[0][1] == live.message.sent_at - timedelta(minutes=5)


async def test_cooldown_starts_after_successful_read_finishes(h):
    h.seed()
    await h.tick(1)
    release = asyncio.Event()
    read = h.channel.history

    async def delayed(*args, **kwargs):
        rows = await read(*args, **kwargs)
        await release.wait()
        return rows

    h.channel.history = delayed
    h.switch("online")
    await h.tick(10)
    await h.tick(20)
    release.set()
    await h.tick(2)
    await h.recovery.cycle
    h.switch("offline")
    await h.tick(44)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert len(h.calls) == 1


async def test_partial_timeout_completes_only_the_conversation_processed(h):
    h.recovery.settings["request_interval_seconds"] = 0
    h.seed()
    group_seed = h.seed(scene="public_group")
    await h.tick(7200)
    missed = event(h.agent)
    read = h.channel.history

    async def partial(cid, **kwargs):
        await read(cid, **kwargs)
        if cid == "owner_private":
            await kwargs["cancel"].wait()
            return [missed]
        raise RuntimeError("fictional interrupted read")

    h.channel.history = partial
    h.switch("online")
    await h.tick(1)
    await h.companion._receive_event(event(h.agent, scene="public_group"))
    await h.tick(42)
    await h.recovery.cycle
    assert h.audit("catch_up.done")[-1]["unseen"] == 1
    assert h.audit("catch_up.failed")[-1]["conversation_id"] == "test_group"
    h.switch("offline")
    await h.tick(1)
    h.channel.history = read
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert [cid for cid, *_ in h.calls] == ["owner_private", "test_group", "test_group"]
    assert h.calls[-1][1] == group_seed.message.sent_at - timedelta(minutes=5)


async def test_realtime_message_received_after_reply_preserves_order(h):
    await h.tick(0.1)
    await h.agent.receive(event(h.agent, "fictional first"))
    await h.agent.drain()
    await h.tick(0.7)
    second = event(h.agent, "fictional second")
    second = second.model_copy(
        update={
            "message": second.message.model_copy(
                update={"sent_at": second.message.sent_at.replace(microsecond=0)}
            )
        }
    )
    await h.agent.receive(second)
    await h.agent.drain()
    await h.tick(1)
    await h.agent.receive(event(h.agent, "fictional third"))
    await h.agent.drain()
    history = [text_parts(m.parts) for m in h.model.requests[-1].messages]
    first_reply = next(i for i, s in enumerate(history) if s == "fictional reply")
    assert first_reply < next(i for i, s in enumerate(history) if "fictional second" in s)


async def test_owner_limit_batch_and_historical_cancel(h, monkeypatch):
    h.seed()
    await h.tick(1)
    history = [event(h.agent, f"fictional {i}") for i in range(54)]
    history.append(event(h.agent, "停"))
    h.history["owner_private"] = history

    async def unexpected_cancel(*args):
        pytest.fail("historical cancellation")

    monkeypatch.setattr(h.agent, "cancel", unexpected_cancel)
    h.switch("online")
    await h.tick(11)
    await h.clock.drain(6000)
    await h.agent.drain()
    assert len(h.model.requests) == len(h.channel.sent) == 1
    assert "更早还有消息没看到" in str(h.model.requests[0].messages)
    assert len(h.agent.ledger.rows("inbound")) == 51
    assert h.audit("catch_up.done")[0]["responding"] == 50


async def test_group_history_only_no_image_fetch_or_model(h):
    h.seed(scene="public_group")
    await h.tick(1)
    group = [event(h.agent, scene="public_group", role="member") for _ in range(205)]
    group[-1] = group[-1].model_copy(
        update={
            "message": group[-1].message.model_copy(
                update={"parts": [ImagePart(raw_ref="fictional")]}
            )
        }
    )
    h.history["test_group"] = group
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    rows = h.agent.ledger.rows("inbound")
    assert len(rows) == 201
    assert all(row["reason"] == "catch_up" for row in rows[1:])
    assert (
        not h.model.requests and not h.agent.media_jobs and not h.agent.ledger.rows("inbound_media")
    )
    audit = h.audit("catch_up.done")[0]
    assert audit["recorded"] == 200 and audit["limit_reached"]
    assert "fictional" not in str(audit)


async def test_group_selects_three_speakers_ten_messages_and_orders_live(h):
    h.seed(scene="public_group")
    await h.tick(1)
    group = []
    for i in range(16):
        group.append(
            event(
                h.agent,
                f"fictional {i}",
                scene="public_group",
                role="member",
                actor=f"member_{i % 4}",
                mention=True,
            )
        )
    h.history["test_group"] = group
    h.switch("online")
    newcomer = event(h.agent, "fictional later", scene="public_group", mention=True)
    await h.companion._receive_event(newcomer)
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert h.audit("catch_up.done")[0]["responding"] == 10
    records = h.agent.ledger.rows("record")
    assert len(records) == 4
    assert records[-1]["source_event_id"] == newcomer.event_id


async def test_timeout_releases_live_and_stop_cancels_read(h):
    h.seed()
    await h.tick(1)
    h.block = True
    h.switch("online")
    await h.tick(9)
    await h.companion._receive_event(event(h.agent))
    await h.tick(30)
    assert len(h.model.requests) == 0
    await h.tick(1)
    await h.agent.drain()
    assert len(h.channel.sent) == 1
    assert h.tokens[0].cancelled
    assert h.audit("catch_up.failed")[0]["code"] == "timeout"
    h.switch("offline")
    await h.tick(61)
    h.switch("online")
    await h.tick(10)
    await h.recovery.stop()
    assert h.tokens[-1].cancelled


@pytest.mark.parametrize("failure", [False, True])
async def test_notice_requires_observed_outage_failure_and_cooldown(h, failure):
    h.supported = failure
    h.failure = RuntimeError("fictional sensitive failure") if failure else None
    h.seed()
    h.clock.advance(1)
    h.switch("online")
    await h.tick(11)
    assert not h.audit("catch_up.notice")
    for gap, expected in [(899, 0), (900, 1), (901, 1), (3 * 3600, 2)]:
        h.switch("offline")
        await h.tick(0)
        h.clock.advance(gap)
        h.switch("online")
        await h.tick(11)
        await h.agent.drain()
        assert len(h.audit("catch_up.notice")) == expected
    assert len(h.model.requests) == 2
    assert all("echo" not in req.callable_tools for req in h.model.requests)
    assert "sensitive" not in str(h.audit("catch_up.failed"))


@pytest.mark.parametrize("guard", ["silenced", "paused", "busy", "successful_empty"])
async def test_notice_suppressed_by_runtime_guard_or_success(h, guard):
    h.seed()
    h.clock.advance(1)
    h.supported = guard == "successful_empty"
    h.switch("online")
    await h.tick(12)
    h.switch("offline")
    await h.tick(0)
    h.clock.advance(900)
    if guard == "silenced":
        h.agent.kernel.delivery.silenced = True
    elif guard == "paused":
        await h.agent.proactive_pause.set(True)
    elif guard == "busy":
        h.agent.batches[("owner_private", "owner")] = {}
    h.switch("online")
    try:
        await h.tick(12)
        assert not h.audit("catch_up.notice") and not h.channel.sent
    finally:
        h.agent.batches.clear()


async def test_group_old_addressed_message_uses_earlier_five_and_chat_window(h):
    # The first segment moves past the addressed message. The next two replies fit
    # in the new segment, so their complete ordinary prefix is comparable.
    h.agent.config["context"] = {"max_messages": 12, "history_step": 10}
    h.recovery.settings["group_scan_max"] = 15
    h.agent.features = h.agent.features.model_copy(update={"supports_images": True})
    features = h.channel.features().model_copy(update={"supports_media_fetch": True})
    h.channel.features = lambda: features

    async def fetch(part, cancel):
        assert part.raw_ref == "fictional old picture"
        return MediaContent(data=encoded_image("PNG"), media_type="image/png")

    h.channel.fetch_media = fetch
    source = event(h.agent, "fictional picture source", scene="public_group")
    source = with_parts(source, [*source.message.parts, ImagePart(raw_ref="fictional known image")])
    h.agent.ledger.claim_inbound(source)
    h.agent.ledger.ignore(source.event_id)
    asset = await h.agent.host.asset_store.put(
        h.agent.cid, encoded_image("PNG", color="blue"), "image/png", "inbound", inbound_only=True
    )
    h.agent.ledger.update_media(source.event_id, 1, "ok", asset)
    group = []
    for index in range(15):
        h.clock.advance(1)
        group.append(
            event(
                h.agent,
                f"fictional-topic-{index}",
                scene="public_group",
                role="member",
                actor="member",
                mention=index == 5,
                reply_to=source.message.ref if index == 0 else None,
            )
        )
        if index == 5:
            incoming = group[-1]
            group[-1] = with_parts(
                incoming, [*incoming.message.parts, ImagePart(raw_ref="fictional old picture")]
            )
    h.history["test_group"] = group
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert len(h.model.requests) == 1
    recovery = h.model.requests[0]
    prefix, tail = split_request(recovery)
    bodies = user_bodies(prefix)
    topics = [int(re.search(r"fictional-topic-(\d+)", body)[1]) for body in bodies]
    assert topics[-6:] == list(range(6))
    assert topics.count(5) == 1 and 14 in topics[:-6]
    assert any(part.type == "image" for part in prefix[-1].parts)
    earlier_picture = prefix[-6]
    assert earlier_picture.role == "user" and "fictional picture source" in text_parts(
        earlier_picture.parts
    )
    assert [p.asset.asset_id for p in earlier_picture.parts if p.type == "image"] == [
        asset.asset_id
    ]
    assert target_numbers(tail) == [label(bodies[-1])]
    assert "当时在聊的" in tail and "这之前还有一段没看到" in tail
    (context_line,) = [line for line in tail.splitlines() if "当时在聊的" in line]
    assert [int(n) for n in re.findall(r"\[#(\d+)\]", context_line)] == [
        label(body) for body in bodies[-6:-1]
    ]
    assert all("当时在聊的" not in body and "现在才看到" not in body for body in bodies)
    for text in ("fictional after recovery", "fictional ordinary follow-up"):
        await ordinary(h.agent, event(h.agent, text, scene="public_group", mention=True))
    _, first, second = h.model.requests
    assert first.messages[0] == recovery.messages[0]
    assert "fictional-topic-5" not in str(first.messages)
    assert_prefix(first, second)


async def test_group_inside_window_catch_up_preserves_complete_prefix(h):
    h.seed(scene="public_group")
    for i in range(3):
        h.clock.advance(1)
        h.history.setdefault("test_group", []).append(
            event(
                h.agent,
                f"fictional missed {i}",
                scene="public_group",
                role="member",
                mention=i == 1,
            )
        )
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    await ordinary(
        h.agent, event(h.agent, "fictional after recovery", scene="public_group", mention=True)
    )
    recovery, normal = h.model.requests
    prefix, tail = split_request(recovery)
    missed = [body for body in user_bodies(prefix) if "fictional missed" in body]
    assert len(missed) == 3
    assert all(f"fictional missed {i}" in body for i, body in enumerate(missed))
    assert target_numbers(tail) == [label(missed[1])]
    assert "现在才看到" in tail and "现在才看到" not in str(prefix)
    assert_prefix(recovery, normal)


async def test_private_older_failed_reply_keeps_batch_last_then_recovers_stable_prefix(h):
    _, trace = h.failed_reply(text="fictional failed original")
    h.clock.advance(1)
    later = event(h.agent, "fictional later history")
    # This is an ordinary, already-visible row at the time of the retry.
    h.agent.ledger.claim_inbound(later)
    h.agent.ledger.ignore(later.event_id)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    assert h.agent.ledger.get("record", trace)["retry_handled_by"]
    for text in ("fictional first ordinary", "fictional second ordinary"):
        await ordinary(h.agent, event(h.agent, text))
    recovery, first, second = h.model.requests
    prefix, tail = split_request(recovery)
    later_body, failed_body = user_bodies(prefix)
    assert "fictional later history" in later_body and "fictional failed original" in failed_body
    assert "当时没发出去" in tail and "当时没发出去" not in str(prefix)
    assert first.messages[0] == recovery.messages[0]
    ordinary_bodies = user_bodies(split_request(first)[0])
    assert (
        "fictional failed original" in ordinary_bodies[0]
        and "fictional later history" in ordinary_bodies[1]
    )
    assert_prefix(first, second)


async def test_history_other_conversation_is_live_while_group_read_is_pending(h):
    h.seed(scene="public_group")
    h.clock.advance(1)
    h.block = True
    h.switch("online")
    await h.tick(12)
    assert h.calls[-1][0] == "test_group"
    before = len(h.model.requests)
    await h.companion._receive_event(event(h.agent, "fictional private"))
    await h.agent.drain()
    assert len(h.model.requests) == before + 1


async def test_quiet_history_and_queued_live_contribute_in_sent_order(h):
    h.seed(scene="public_group")
    h.clock.advance(1)
    old = event(h.agent, "fictional older", scene="public_group", role="member")
    h.clock.advance(20)
    h.history["test_group"] = [old]
    h.switch("online")
    await h.tick(1)
    live = event(h.agent, "fictional newer", scene="public_group", mention=True)
    live = live.model_copy(
        update={
            "message": live.message.model_copy(
                update={"sent_at": old.message.sent_at - timedelta(milliseconds=250)}
            )
        }
    )
    await h.companion._receive_event(live)
    await h.tick(12)
    await h.recovery.cycle
    await h.agent.drain()
    followup = event(h.agent, "fictional question", scene="public_group", mention=True)
    await h.agent.receive(followup)
    await h.agent.drain()
    text = "\n".join(text_parts(msg.parts) for msg in h.model.requests[-1].messages)
    assert text.index("fictional older") < text.index("fictional newer")


async def test_name_judgment_and_safety_pause_cover_historical_batches(h, monkeypatch):
    from clytie.sdk.behavior import Judge, Skip

    from .test_agent_judgment import FACTS

    h.seed(scene="public_group")
    h.clock.advance(1)
    item = event(h.agent, "fictional_internal", scene="public_group", role="member")
    h.history["test_group"] = [item]
    original = h.agent.host.behavior

    async def opinions(cid, point, arg, **kwargs):
        if point == "attention":
            assert arg[0].addressed.name == "internal"
            if len(arg) == 2:
                kwargs["judge_origin"].append(None)
                return Judge(facts=FACTS.model_copy(update={"name_hit": True}))
            return Skip()
        return await original(cid, point, arg, **kwargs)

    monkeypatch.setattr(h.agent.host, "behavior", opinions)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    await h.clock.drain(512)
    assert len(h.model.requests) == 1 and not h.channel.sent
    h.switch("offline")
    await h.tick(61)
    paused = event(h.agent, scene="public_group", role="member", mention=True)
    h.history["test_group"].append(paused)
    monkeypatch.setattr(h.agent.safety_belt, "paused", lambda cid: True)
    h.switch("online")
    await h.tick(12)
    await h.recovery.cycle
    assert h.agent.ledger.get("inbound", paused.event_id)["reason"] == "safety_paused"
    assert h.audit("catch_up.done")[-1]["responding"] == 0
    assert len(h.model.requests) == 1


async def test_production_feed_storage_owner_health_and_no_private_payload(tmp_path, monkeypatch):
    from clytie.backup.coordination import run_sync
    from clytie.sdk.testing import FakeChannel, MockClock

    from .test_storage_agent_lifecycle import inbound, private_home

    state = "offline"
    monkeypatch.setattr(FakeChannel, "state", lambda _: ChannelState(status=state), raising=False)
    with_history = FakeChannel.features
    monkeypatch.setattr(
        FakeChannel,
        "features",
        lambda channel: with_history(channel).model_copy(update={"supports_history": True}),
    )
    runtime = Companion(private_home(tmp_path), "companion_a", MockClock())

    async def history(channel, cid, **kwargs):
        if cid == "test_group":
            raise RuntimeError("fictional detail")
        return rows

    monkeypatch.setattr(FakeChannel, "history", history, raising=False)
    await runtime.start()
    try:
        ledger = runtime.agent.ledger
        for seed in [inbound(runtime), inbound(runtime, scene="public_group")]:
            await run_sync(ledger, ledger.claim_inbound, seed)
        runtime.clock.advance(1)
        state = "online"
        rows = [inbound(runtime, text="fictional private material") for _ in range(50)]
        recovery = next(iter(runtime.catch_up.values()))
        recovery.settings["request_interval_seconds"] = 0
        recovery.observe()
        await runtime.clock.advance_and_drain(10)
        await recovery.cycle
        await runtime.agent.drain()
        audit = [
            r
            for r in await run_sync(ledger, ledger.rows, "audit")
            if r["kind"].startswith("catch_up.")
        ]
        assert [(r["kind"], r.get("read")) for r in audit] == [
            ("catch_up.done", 50),
            ("catch_up.failed", None),
        ]
        assert "catch_up.failed=1" in runtime.health()["warnings"]
        assert "fictional" not in str(audit) + str(runtime.health()["warnings"])
        assert runtime.storage_owner.status()["finalizers"] <= 1
    finally:
        await runtime.stop()
