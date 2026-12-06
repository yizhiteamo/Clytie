import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import Random

import pytest

from clytie.sdk import CancelToken, ProactiveOutcome, ProactiveSubmission
from clytie.sdk.testing import FakeChannel, FakeContext, FakeModel, MockClock
from clytie.sdk.testing.samples import sample_event, sample_intent, sample_request
from clytie.sdk.types import Addressed, BusEvent, ChatMessage, ReplyDraft, TextPart, Tick

ROOT = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=8))
TARGET = "test_private"


def local(day, hm):
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=TZ)


class Submit:
    def __init__(self):
        self.calls = []
        self.materials = []
        self.admission = "accepted"
        self.outcomes = {}
        self.queries = []

    async def submit(self, cid, *, topic, reason, tools, material=None):
        self.calls.append((cid, topic, reason, tools))
        self.materials.append(material)
        if cid != TARGET:
            raise ValueError("proactive target denied")
        if self.admission != "accepted":
            return ProactiveSubmission(status=self.admission)
        trace = f"{len(self.calls):032x}"
        self.outcomes[trace] = ProactiveOutcome(status="pending")
        return ProactiveSubmission(status="accepted", trace_id=trace)

    async def result(self, trace):
        self.queries.append(trace)
        return self.outcomes.get(trace, ProactiveOutcome(status="not_found"))


def load_plugin():
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    entry, name = manifest["entry"].split(":")
    path = ROOT / f"{entry}.py"
    assert path.is_file(), "缺少主动私聊插件入口"
    spec = importlib.util.spec_from_file_location(
        "proactive_chat_test", path, submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return getattr(module, name)()


async def setup(tmp_path, start=None, seed=0, **config):
    clock = MockClock(start or local("2026-06-15", "10:00"), local_tz=TZ)
    ctx = FakeContext(
        root=tmp_path,
        plugin_id="proactive-chat",
        clock=clock,
        random=Random(seed),
        config={"conversation": TARGET, **config},
    )
    ctx.proactive = Submit()
    plugin = load_plugin()
    await plugin.start(ctx)
    return plugin, ctx


async def tick(plugin, clock):
    await plugin.on_tick(
        Tick(schedule_id="tick", scheduled_at=clock.now(), now=clock.now(), missed=0)
    )


def incoming(clock, *, actor="owner", kind="private", index=1, **marks):
    incoming = sample_event(clock)
    ref = incoming.message.ref.model_copy(
        update={
            "conversation_id": TARGET if kind == "private" else "test_group",
            "platform_message_id": f"fake-{index}",
        }
    )
    sender = incoming.message.sender.model_copy(update={"role": actor, "actor_id": f"test_{actor}"})
    return incoming.model_copy(
        update={
            "event_id": f"fake-channel:fake-{index}",
            "addressed": Addressed(**marks),
            "message": incoming.message.model_copy(update={"ref": ref, "sender": sender}),
            "conversation": incoming.conversation.model_copy(
                update={
                    "conversation_id": ref.conversation_id,
                    "kind": kind,
                    "scene": "public_group" if kind == "group" else "owner_private",
                }
            ),
        }
    )


def bus(clock, name, **payload):
    return BusEvent(name=name, at=clock.now(), source="core", payload=payload)


async def receipt(plugin, clock, trace, *, cid=TARGET, intent_id="2" * 32):
    await plugin.on_event(
        bus(clock, "reply.sent", trace_id=trace, conversation_id=cid, intent_ids=[intent_id])
    )


def draft(clock, trace, text, *, task_id=None, focus=None):
    return ReplyDraft(
        conversation=incoming(clock).conversation,
        form="plain",
        trace_id=trace,
        task_id=task_id,
        focus=focus,
        parts=[TextPart(text=text)] if text else [],
    )


async def status(plugin):
    response = await plugin.status({})
    assert response["status"] == 200
    return response["json"]


def test_declares_only_schedule_observation_status_and_submit_permission():
    path = ROOT / "plugin.json"
    assert path.is_file(), "缺少插件清单"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest["permissions"] == ["message.proactive"]
    assert manifest["config"]["required"] == ["conversation"]
    assert manifest["contributes"]["api_routes"][0]["path"] == "/plugins/proactive-chat/status"
    assert manifest["contributes"]["schedule"][0]["every"] == "PT1M"
    assert set(manifest["contributes"]["events"]["subscribe"]) == {"message.received", "reply.sent"}
    assert manifest["contributes"]["services"] == [
        {"name": "proactive.news", "version": "1.0", "methods": ["offer"], "handler": "service"}
    ]


async def test_unsettled_opening_cannot_overlap_a_new_topic_or_be_replayed_after_restart(tmp_path):
    p, ctx = await setup(tmp_path, start=local("2026-06-15", "00:00"), morning_jitter_minutes=0)
    ctx.clock.advance(9.5 * 3600)
    await tick(p, ctx.clock)
    assert [call[2] for call in ctx.proactive.calls] == ["good_morning"]
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    await p.stop()
    ctx.clock.advance(25 * 3600)
    p = load_plugin()
    await p.start(ctx)
    assert ctx.proactive.queries[-1] == f"{1:032x}"
    ctx.clock.advance(3 * 3600)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    assert (await status(p))["declines_today"] == 0


async def test_split_group_reply_uses_actual_focus_and_last_part_receipt(tmp_path):
    p, ctx = await setup(tmp_path)
    member = incoming(ctx.clock, kind="group", index=1, actor="member")
    owner = incoming(ctx.clock, kind="group", index=2)
    for event in (member, owner):
        await p.incoming(event)
    trace = "c" * 32
    await p.on_event(
        bus(
            ctx.clock,
            "message.received",
            event_id=member.event_id,
            trace_id=trace,
            scene="public_group",
            conversation_id="test_group",
            actor_id="test_member",
        )
    )
    await p.focus(
        draft(ctx.clock, trace, "test text", focus=owner.message.ref).model_copy(
            update={"conversation": owner.conversation}
        )
    )
    first = sample_intent().model_copy(update={"trace_id": trace})
    second = first.model_copy(update={"intent_id": "9" * 32})
    await p.before_send([first, second])
    await receipt(p, ctx.clock, trace, cid="test_group", intent_id=first.intent_id)
    ctx.clock.advance(3)
    await receipt(p, ctx.clock, trace, cid="test_group", intent_id=second.intent_id)
    assert p.schedule.state.last_chat == ctx.clock.now().timestamp()
    assert "test text" not in json.dumps(await ctx.storage.get("schedule"))


async def test_uses_topic_and_tools_and_counts_the_first_sent_at_once(tmp_path):
    p, ctx = await setup(tmp_path, topics=["long_silence"])
    clock = ctx.clock
    clock.advance(3 * 3600)
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 1
    cid, topic, reason, tools = ctx.proactive.calls[0]
    assert (cid, reason, tools) == (TARGET, "long_silence", True)
    assert topic and "没回" not in topic and reason not in topic
    assert (await status(p))["attempts_today"] == 1
    assert (await status(p))["openings_today"] == 0
    trace = f"{1:032x}"
    await receipt(p, clock, trace)
    await receipt(p, clock, trace, intent_id="4" * 32)
    ctx.proactive.outcomes[trace] = ProactiveOutcome(status="sent", sent_at=clock.now())
    await tick(p, clock)
    assert ctx.proactive.queries == [trace]
    assert (await status(p))["openings_today"] == 1
    assert (await status(p))["unanswered"] == 1
    clock.advance(3 * 3600)
    await tick(p, clock)
    assert "不要追问" in ctx.proactive.calls[-1][1]
    assert "不要抱怨" in ctx.proactive.calls[-1][1]
    assert "fictional" not in str(await status(p))


@pytest.mark.parametrize(
    "kind,marks,actor,chat",
    [
        ("private", {}, "owner", True),
        ("group", {"mention": True}, "owner", True),
        ("group", {"reply_to_self": True}, "owner", True),
        ("group", {"name": "internal"}, "owner", True),
        ("group", {}, "owner", False),
        ("group", {"mention": True}, "member", False),
    ],
)
async def test_only_interaction_with_owner_resets_silence(tmp_path, kind, marks, actor, chat):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[2, 2])
    clock = ctx.clock
    clock.advance(90 * 60)
    await p.incoming(incoming(clock, actor=actor, kind=kind, **marks))
    assert (p.schedule.state.owner_seen_at == clock.now().timestamp()) == (actor == "owner")
    clock.advance(30 * 60)
    await tick(p, clock)
    assert len(ctx.proactive.calls) == (0 if chat else 1)


async def test_sent_group_reply_to_owner_counts_without_a_mention(tmp_path):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[2, 2])
    clock = ctx.clock
    clock.advance(3600)
    event = incoming(clock, kind="group")
    await p.incoming(event)
    trace = "a" * 32
    await p.on_event(
        bus(
            clock,
            "message.received",
            event_id=event.event_id,
            trace_id=trace,
            scene="public_group",
            conversation_id="test_group",
            actor_id="test_owner",
        )
    )
    sent = sample_intent().model_copy(update={"trace_id": trace})
    await p.before_send([sent])
    await receipt(p, clock, trace, cid="test_group", intent_id="d" * 32)
    assert p.schedule.state.last_chat is None
    await receipt(p, clock, trace, cid="test_group", intent_id=sent.intent_id)
    clock.advance(3600)
    await tick(p, clock)
    assert not ctx.proactive.calls
    clock.advance(3600)
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 1


@pytest.mark.parametrize("admission", ["busy", "paused"])
async def test_busy_and_paused_retry_at_next_tick_without_an_attempt(tmp_path, admission):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[2, 2])
    ctx.proactive.admission = admission
    ctx.clock.advance(2 * 3600)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    assert (await status(p))["attempts_today"] == (await status(p))["openings_today"] == 0
    ctx.proactive.admission = "accepted"
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2
    assert (await status(p))["attempts_today"] == 1
    assert (await status(p))["openings_today"] == 0


async def test_invalid_target_stops_attempting(tmp_path):
    p, ctx = await setup(tmp_path, conversation="test_group", topics=["long_silence"])
    ctx.clock.advance(3 * 3600)
    await tick(p, ctx.clock)
    assert (await status(p))["configuration_error"]
    ctx.clock.advance(3 * 3600)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1


async def test_restarting_the_plugin_does_not_repeat_missed_openings(tmp_path):
    p, ctx = await setup(tmp_path, silence_hours=[2, 2])
    ctx.clock.advance(2 * 3600)
    await tick(p, ctx.clock)
    trace = f"{1:032x}"
    ctx.proactive.outcomes[trace] = ProactiveOutcome(status="sent", sent_at=ctx.clock.now())
    await p.stop()
    ctx.clock.advance(26 * 3600)
    p = load_plugin()
    await p.start(ctx)
    assert (await status(p))["unanswered"] == 1
    assert ctx.proactive.queries == [trace]
    assert (await status(p))["openings_today"] == 0
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    ctx.clock.advance(2 * 3600)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2


async def test_reading_status_at_midnight_preserves_the_new_days_schedule(tmp_path):
    p, ctx = await setup(tmp_path, start=local("2026-06-15", "23:59"))
    ctx.clock.advance(60)
    await status(p)
    saved = await ctx.storage.get("schedule")
    assert saved["day"] == "2026-06-16"
    assert saved["morning_at"] == p.schedule.state.morning_at
    assert saved["festival_at"] == p.schedule.state.festival_at


@pytest.mark.parametrize("outcome", ["failed", "interrupted", "not_found"])
async def test_unsent_outcomes_wait_thirty_minutes_for_a_new_attempt(tmp_path, outcome):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[1, 1])
    clock = ctx.clock
    clock.advance(3600)
    await tick(p, clock)
    first = f"{1:032x}"
    ctx.proactive.outcomes[first] = ProactiveOutcome(status=outcome)
    clock.advance(60)
    await tick(p, clock)
    before = await status(p)
    assert before["openings_today"] == before["unanswered"] == before["declines_today"] == 0
    assert before["attempts_today"] == 1
    assert p.schedule.wait_reason(clock.now()) == "after_" + outcome
    clock.advance(1799)
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 1
    clock.advance(1)
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 2
    assert list(p.schedule.state.pending) == [f"{2:032x}"]
    assert ctx.proactive.queries == [first]


async def test_confirmed_decline_retries_only_its_topic_and_counts_once(tmp_path):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[1, 1])
    ctx.clock.advance(3600)
    await tick(p, ctx.clock)
    trace = f"{1:032x}"
    ctx.clock.advance(60)
    ctx.proactive.outcomes[trace] = ProactiveOutcome(status="declined")
    now = ctx.clock.now()
    await tick(p, ctx.clock)
    row = await status(p)
    assert row["declines_today"] == row["attempts_today"] == 1
    assert row["openings_today"] == row["unanswered"] == 0
    due = datetime.fromisoformat(row["next_opening_at"])
    assert now + timedelta(hours=1) <= due <= now + timedelta(hours=2)
    ctx.clock.set(due)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2
    assert (await status(p))["declines_today"] == 1


async def test_morning_failure_retries_only_within_configured_wake_window(tmp_path):
    p, ctx = await setup(
        tmp_path,
        start=local("2026-06-15", "00:00"),
        seed=1,
        topics=["good_morning"],
        morning_jitter_minutes=60,
    )
    ctx.clock.set(local("2026-06-15", "09:56"))
    await tick(p, ctx.clock)
    trace = f"{1:032x}"
    assert len(ctx.proactive.calls) == 1
    ctx.proactive.outcomes[trace] = ProactiveOutcome(status="failed")
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    ctx.clock.advance(30 * 60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2


async def test_superseded_counts_as_chatting_preserving_actual_owner_time(tmp_path):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[1, 1])
    clock = ctx.clock
    clock.advance(3600)
    await tick(p, clock)
    trace = f"{1:032x}"
    clock.advance(15)
    await p.incoming(incoming(clock))
    owner_at = clock.now()
    ctx.proactive.outcomes[trace] = ProactiveOutcome(status="superseded")
    clock.advance(45)
    await tick(p, clock)
    row = await status(p)
    assert row["openings_today"] == row["unanswered"] == row["declines_today"] == 0
    assert row["attempts_today"] == 1
    assert datetime.fromisoformat(row["next_opening_at"]) == owner_at + timedelta(hours=1)


@pytest.mark.parametrize("outcome", ["unknown", "interrupted", "not_found"])
async def test_restart_reconciles_persisted_trace_and_never_replays_it(tmp_path, outcome):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[1, 1])
    ctx.clock.advance(3600)
    await tick(p, ctx.clock)
    trace = f"{1:032x}"
    await p.stop()
    ctx.clock.advance(24 * 3600)
    if outcome == "not_found":
        del ctx.proactive.outcomes[trace]
    else:
        ctx.proactive.outcomes[trace] = ProactiveOutcome(status=outcome)
    p = load_plugin()
    await p.start(ctx)
    assert ctx.proactive.queries == [trace] and len(ctx.proactive.calls) == 1
    assert not p.schedule.state.pending
    row = await status(p)
    assert row["attempts_today"] == 0 and row["declines_today"] == 0
    assert row["openings_today"] == row["unanswered"] == (1 if outcome == "unknown" else 0)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    ctx.clock.advance(3600)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2 and list(p.schedule.state.pending) == [f"{2:032x}"]


class TimelineModel(FakeModel):
    scenario = "sent"

    async def generate(self, request, cancel):
        result = await super().generate(request, cancel)
        if self.scenario == "failed":
            return result.model_copy(update={"finish": "error", "text": None})
        if self.scenario == "declined":
            return result.model_copy(update={"text": ""})
        return result


class TimelineChannel(FakeChannel):
    uncertain = False

    async def send(self, intent, cancel):
        result = await super().send(intent, cancel)
        if self.uncertain:
            return result.model_copy(update={"status": "unknown", "platform_message_id": None})
        return result


async def model_outcome(clock, model, channel, trace, topic, scenario):
    model.scenario = scenario
    req = sample_request(clock).model_copy(
        update={
            "trace_id": trace,
            "messages": [ChatMessage(role="system", parts=[TextPart(text=topic)])],
        }
    )
    turn = await model.generate(req, CancelToken())
    if turn.finish == "error":
        return ProactiveOutcome(status="failed")
    if not turn.text:
        return ProactiveOutcome(status="declined")
    if scenario == "superseded":
        return ProactiveOutcome(status="superseded")
    intent = sample_intent().model_copy(
        update={
            "kind": "proactive",
            "conversation_id": TARGET,
            "intent_id": trace,
            "trace_id": trace,
            "parts": [TextPart(text=turn.text)],
        }
    )
    channel.uncertain = scenario == "unknown"
    received = await channel.send(intent, CancelToken())
    return ProactiveOutcome(
        status=received.status, sent_at=received.at if received.status == "sent" else None
    )


async def test_three_day_timeline(tmp_path):
    """按清单启动插件。假宿主只通过正式 submit/result 协议返回准入与交付结果。"""
    start = local("2026-09-18", "00:00")
    p, ctx = await setup(tmp_path, start=start)
    clock = ctx.clock
    model, channel = TimelineModel(ctx), TimelineChannel(ctx)
    script = iter(
        ["sent", "declined", "superseded", "failed", "interrupted", "not_found", "unknown"]
    )
    owner = {
        (18, "09:55"): "private",
        (18, "12:25"): "group",
        (18, "16:05"): "private",
        (19, "10:55"): "private",
        (19, "15:07"): "group",
        (19, "23:40"): "private",
    }
    assert [p.calendar.day((start + timedelta(days=n)).date())[0] for n in range(3)] == [
        True,
        False,
        True,
    ]
    rows, waits = [], []
    accepted = 0
    for minute in range(3 * 24 * 60):
        now = clock.now().astimezone(TZ)
        kind = owner.get((now.day, now.strftime("%H:%M")))
        if kind:
            await p.incoming(incoming(clock, index=minute, kind=kind, mention=kind == "group"))
        calls = ctx.proactive.calls
        ctx.proactive.admission = {0: "busy", 1: "paused"}.get(len(calls), "accepted")
        await tick(p, clock)
        if len(calls) == len(rows):
            wait = p.schedule.wait_reason(now)
            if wait not in waits:
                waits.append(wait)
        else:
            cid, topic, reason, tools = calls[-1]
            assert cid == TARGET and tools
            trace = f"{len(calls):032x}"
            outcome = ctx.proactive.admission
            if outcome == "accepted":
                accepted += 1
                scenario = next(script, "sent")
                if scenario == "interrupted":
                    await p.stop()
                    ctx.proactive.outcomes[trace] = ProactiveOutcome(status="interrupted")
                    p = load_plugin()
                    await p.start(ctx)
                    assert ctx.proactive.queries[-1] == trace and len(calls) == len(rows) + 1
                    outcome = "interrupted"
                elif scenario == "not_found":
                    del ctx.proactive.outcomes[trace]
                    outcome = "not_found"
                else:
                    if scenario == "superseded":
                        await p.incoming(incoming(clock, index=minute))
                    result = await model_outcome(clock, model, channel, trace, topic, scenario)
                    ctx.proactive.outcomes[trace] = result
                    outcome = result.status
            rows.append(
                (
                    now.strftime("%m-%d %H:%M"),
                    reason,
                    outcome,
                    ",".join(waits) or "next_tick",
                )
            )
            waits.clear()
        if now.strftime("%H:%M") == "23:59":
            date_rows = [row[2] for row in rows if row[0].startswith(now.strftime("%m-%d"))]
            daily = await status(p)
            assert daily["attempts_today"] == sum(v not in {"busy", "paused"} for v in date_rows)
            assert daily["openings_today"] == sum(v in {"sent", "unknown"} for v in date_rows)
            assert daily["declines_today"] == date_rows.count("declined")
        clock.advance(60)
    outcomes = [row[2] for row in rows]
    assert set(outcomes) == {
        "busy",
        "paused",
        "sent",
        "unknown",
        "declined",
        "superseded",
        "failed",
        "interrupted",
        "not_found",
    }
    assert accepted == len(rows) - 2
    assert len(model.requests) == accepted - 2
    assert len(channel.sent) == outcomes.count("sent") + outcomes.count("unknown")
    assert len(set(ctx.proactive.queries)) == accepted
    assert len({row[0][:5] for row in rows}) == 3
    assert all(row[3] for row in rows)
    assert (
        sum(reason == "good_morning" and outcome == "sent" for _, reason, outcome, _ in rows) == 3
    )
    assert (await status(p))["unanswered"] >= 4
    assert any("unanswered_240" in row[3] for row in rows)
    for row in rows:
        print(" | ".join(row))


async def offer(plugin, key, tier, *, at=None, source_count=1):
    return (
        await plugin.service(
            "offer",
            {
                "key": key,
                "tier": tier,
                "title": "演示新闻 " + key,
                "summary": "虚构的公开摘要",
                "sources": [
                    {"name": f"Site {i}", "url": f"https://site{i}.example/story/{key}"}
                    for i in range(source_count)
                ],
                "time": (at or plugin.ctx.clock.now()).isoformat(),
            },
        )
    )["status"]


def finish(ctx, outcome):
    trace = f"{len(ctx.proactive.calls):032x}"
    ctx.proactive.outcomes[trace] = ProactiveOutcome(
        status=outcome, sent_at=ctx.clock.now() if outcome == "sent" else None
    )


async def schedule_panel(plugin):
    manifest = json.loads((ROOT / "plugin.json").read_text("utf-8"))["contributes"]
    path = "/plugins/proactive-chat/panels/schedule"
    assert manifest.get("webui_panels") == [
        dict(
            id="schedule",
            title="今天的安排",
            kind="schedule",
            placement="overview",
            data_route=path,
        )
    ]
    route = next(r for r in manifest["api_routes"] if r["method"] == "GET" and r["path"] == path)
    return (await getattr(plugin, route["handler"])({}))["json"]


async def whim_setup(tmp_path, **changes):
    # 这段时间恰好能放下三个点，分别是 09:30、10:00、10:30。
    config = {
        "topics": ["whim"],
        "owner_rest": {"from": "10:31", "to": "08:00"},
        "whim_per_day": 3,
    }
    return await setup(tmp_path, start=local("2026-06-15", "07:00"), **(config | changes))


async def test_whim_daily_plan_survives_restart_and_replans_tomorrow(tmp_path):
    p, ctx = await setup(
        tmp_path,
        start=local("2026-06-15", "07:00"),
        owner_rest={"from": "22:00", "to": "11:00"},
        min_gap_minutes=75,
    )
    slots = (await schedule_panel(p))["items"]
    assert len(slots) == (await status(p))["whim_today"] == 5
    times = [local("2026-06-15", slot["at"]) for slot in slots]
    assert all("11:00" <= row["at"] < "22:00" and row["state"] == "planned" for row in slots)
    assert all(b - a >= timedelta(minutes=75) for a, b in zip(times, times[1:]))
    assert not (await status(p))["whim_reduced"]
    ctx.clock.set(times[0] + timedelta(minutes=1))
    ctx.config = {**ctx.config, "whim_per_day": 20, "topics": ["whim"]}
    p = load_plugin()
    await p.start(ctx)
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls
    assert (await schedule_panel(p))["items"] == [{**slots[0], "state": "skipped"}, *slots[1:]]
    row = await status(p)
    assert row["next_whim_at"] == times[1].isoformat() and row["whim_used_today"] == 0
    assert not row["whim_reduced"]
    ctx.clock.set(local("2026-06-16", "00:00"))
    row = await status(p)
    assert row["whim_today"] == 9 and row["whim_reduced"]
    assert len((await schedule_panel(p))["items"]) == 9


async def test_whim_no_shared_awake_time(tmp_path):
    p, ctx = await whim_setup(
        tmp_path, companion_rest={"workday": {"from": "08:00", "to": "10:31"}}
    )
    row = await status(p)
    assert row["whim_today"] == 0 and row["whim_reduced"] and row["next_whim_at"] is None
    ctx.clock.set(local("2026-06-15", "10:31"))
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls


async def test_whim_waits_for_news_and_festival(tmp_path):
    p, ctx = await whim_setup(tmp_path, topics=["festival", "whim"])
    p.calendar.year(2026)["festivals"]["2026-06-15"] = ["测试节"]
    p.schedule.state.festival_at = local("2026-06-15", "10:00").timestamp()
    await offer(p, "story", "brief")
    p.schedule.state.brief_delay_minutes = 30
    ctx.clock.set(local("2026-06-15", "10:00"))
    await offer(p, "headline", "breaking")
    for reason in ("news_breaking", "news_brief", "festival", "whim"):
        before = len(ctx.proactive.calls)
        await tick(p, ctx.clock)
        assert len(ctx.proactive.calls) == before + 1 and ctx.proactive.calls[-1][2] == reason
        finish(ctx, "declined")
        ctx.clock.advance(60)


async def test_whim_instruction_chat_gap_unanswered_and_deferral(tmp_path):
    p, ctx = await whim_setup(tmp_path, backoff_minutes=[35])
    clock = ctx.clock
    clock.set(local("2026-06-15", "09:30"))
    await p.incoming(incoming(clock))
    await tick(p, clock)
    clock.advance(599)
    await tick(p, clock)
    assert not ctx.proactive.calls
    clock.advance(1)
    await tick(p, clock)
    topic = (
        "想起什么就可以找主人聊聊。比如你最近画的画、发的动态，你们之前聊过的事，"
        "或者你自己正在想的事。想说就说，没什么想说的就不说，不用硬找话题。"
    )
    assert ctx.proactive.calls == [(TARGET, topic, "whim", True)]
    finish(ctx, "sent")
    for hm in ("10:00", "10:10", "10:14"):
        clock.set(local("2026-06-15", hm))
        await tick(p, clock)
        assert len(ctx.proactive.calls) == 1
    clock.advance(60)
    await tick(p, clock)
    assert ctx.proactive.calls[1] == (
        TARGET,
        topic + "主人之前没回，可能只是没看到。不要追问，也不要抱怨。",
        "whim",
        True,
    )
    finish(ctx, "sent")
    await p.incoming(incoming(clock, index=2))
    clock.set(local("2026-06-15", "10:30"))
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 2
    assert (await status(p))["unanswered"] == 0


@pytest.mark.parametrize("admission", ["paused", "busy"])
async def test_whim_expires_at_next_slot_and_rest(tmp_path, admission):
    p, ctx = await whim_setup(tmp_path)
    ctx.proactive.admission = admission
    ctx.clock.set(local("2026-06-15", "09:30"))
    await tick(p, ctx.clock)
    ctx.proactive.admission = "accepted"
    ctx.clock.set(local("2026-06-15", "10:00"))
    await tick(p, ctx.clock)
    finish(ctx, "declined")
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2
    assert (await status(p))["whim_used_today"] == 1
    ctx.proactive.admission = admission
    ctx.clock.set(local("2026-06-15", "10:30"))
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 3
    ctx.proactive.admission = "accepted"
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 3 and (await status(p))["next_whim_at"] is None
    assert [slot["state"] for slot in (await schedule_panel(p))["items"]] == ["skipped"] * 3


@pytest.mark.parametrize(
    "outcome", ["sent", "unknown", "declined", "failed", "interrupted", "not_found", "superseded"]
)
async def test_whim_result_consumes_only_one_slot(tmp_path, outcome):
    p, ctx = await whim_setup(tmp_path, max_openings_per_day=1)
    ctx.clock.set(local("2026-06-15", "09:30"))
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    finish(ctx, outcome)
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    delivered = outcome in {"sent", "unknown"}
    row = await status(p)
    assert row["whim_used_today"] == row["attempts_today"] == 1
    assert row["openings_today"] == int(delivered)
    assert row["declines_today"] == int(outcome == "declined")
    if outcome == "superseded":
        assert p.schedule.state.last_chat == ctx.clock.now().timestamp()
    items = (await schedule_panel(p))["items"]
    assert len(items) == 3
    assert items[0] == {
        "at": "09:30",
        "label": "想起来就说",
        "state": "done" if delivered else "skipped",
    }
    ctx.clock.advance(28 * 60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == (1 if delivered else 2)


@pytest.mark.parametrize("config", [{"topics": ["festival"]}, {"whim_per_day": 0}])
async def test_whim_disabled(tmp_path, config):
    p, ctx = await whim_setup(tmp_path, **config)
    ctx.clock.set(local("2026-06-15", "10:30"))
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls and (await status(p))["whim_today"] == 0
    assert not (await schedule_panel(p))["items"]


async def test_whim_upgrade_and_disable_keep_the_day_plan(tmp_path):
    p, ctx = await whim_setup(tmp_path)
    saved = await ctx.storage.get("schedule")
    for key in ("whim_slots", "whim_reduced", "busy_step", "busy_until"):
        saved.pop(key)
    await ctx.storage.set("schedule", saved)
    ctx.clock.set(local("2026-06-15", "09:45"))
    p = load_plugin()
    await p.start(ctx)
    assert [r["at"] for r in (await schedule_panel(p))["items"]] == ["10:00", "10:30"]
    ctx.config = {**ctx.config, "topics": []}
    p = load_plugin()
    await p.start(ctx)
    ctx.clock.advance(15 * 60)
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls and (await status(p))["next_whim_at"] is None
    assert all(r["state"] == "skipped" for r in (await schedule_panel(p))["items"])


@pytest.mark.parametrize("admission", ["busy", "paused"])
async def test_whim_defers_within_slot_after_priority_and_admission(tmp_path, admission):
    p, ctx = await whim_setup(tmp_path, topics=["good_morning", "whim"], morning_jitter_minutes=0)
    clock = ctx.clock
    clock.set(local("2026-06-15", "09:30"))
    await tick(p, clock)
    assert [r[2] for r in ctx.proactive.calls] == ["good_morning"]
    finish(ctx, "declined")
    clock.advance(60)
    ctx.proactive.admission = admission
    await tick(p, clock)
    assert (await status(p))["whim_used_today"] == 0
    clock.advance(60)
    ctx.proactive.admission = "accepted"
    await tick(p, clock)
    assert [r[2] for r in ctx.proactive.calls] == ["good_morning", "whim", "whim"]
    finish(ctx, "sent")
    await p.incoming(incoming(clock))
    clock.set(local("2026-06-15", "10:00"))
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 3
    clock.advance(120)
    await tick(p, clock)
    assert len(ctx.proactive.calls) == 4 and ctx.proactive.calls[-1][2] == "whim"


async def test_whim_crash_and_next_day_receipt_do_not_replay_or_consume_new_slot(tmp_path):
    p, ctx = await whim_setup(tmp_path)
    ctx.clock.set(local("2026-06-15", "09:30"))
    now = ctx.clock.now()
    p.schedule.reserve(p.schedule.next_topic(now), now)
    await p.save()
    p = load_plugin()
    await p.start(ctx)
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls
    ctx.clock.advance(30 * 60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    finish(ctx, "sent")
    ctx.clock.set(local("2026-06-16", "07:00"))
    p = load_plugin()
    await p.start(ctx)
    row = await status(p)
    assert row["whim_used_today"] == row["openings_today"] == 0
    assert all(r["state"] == "planned" for r in (await schedule_panel(p))["items"])
    assert ctx.proactive.queries == [f"{1:032x}"]


async def test_busy_spacing_over_three_hours_and_reset(tmp_path):
    p, ctx = await setup(tmp_path, topics=["long_silence"], silence_hours=[1, 1])
    ctx.clock.advance(3600)
    ctx.proactive.admission = "busy"
    minutes = []
    for minute in range(180):
        if minute == 2:
            await offer(p, "breaking", "breaking")
            p = load_plugin()
            await p.start(ctx)
        await tick(p, ctx.clock)
        if len(ctx.proactive.calls) > len(minutes):
            minutes.append(minute)
        ctx.clock.advance(60)
    assert minutes[:6] == [0, 1, 3, 8, 18, 28]
    assert minutes[4:] == list(range(18, 180, 10))
    assert len(minutes) <= 25 and (await status(p))["attempts_today"] == 0
    ctx.proactive.admission = "accepted"
    ctx.clock.advance(8 * 60)
    await tick(p, ctx.clock)
    assert ctx.proactive.calls[-1][2] == "news_breaking"
    finish(ctx, "declined")
    ctx.proactive.admission = "busy"
    for _ in range(2):
        ctx.clock.advance(60)
        await tick(p, ctx.clock)
    assert [r[2] for r in ctx.proactive.calls[len(minutes) :]] == [
        "news_breaking",
        "long_silence",
        "long_silence",
    ]


async def test_busy_preserves_morning_and_brief_deadlines(tmp_path):
    p, ctx = await setup(
        tmp_path,
        start=local("2026-06-15", "07:00"),
        topics=["good_morning"],
        morning_jitter_minutes=0,
    )
    await offer(p, "paper", "brief")
    ctx.proactive.admission = "busy"
    for hm in ("09:30", "09:31", "13:59", "14:00", "14:01", "14:30"):
        ctx.clock.set(local("2026-06-15", hm))
        await tick(p, ctx.clock)
    assert [r[2] for r in ctx.proactive.calls] == ["good_morning", "news_brief"]


async def test_whim_three_days_of_frequent_chat(tmp_path):
    p, ctx = await setup(
        tmp_path, start=local("2026-06-15", "00:00"), whim_per_day=10, silence_hours=[1, 2]
    )
    timeline = []
    for minute in range(3 * 24 * 60):
        now = ctx.clock.now().astimezone(TZ)
        if now.hour >= 8 and (minute % 1440 - 8 * 60) % 45 == 0:
            await p.incoming(incoming(ctx.clock, index=minute))
            last_chat = now
        await tick(p, ctx.clock)
        if len(ctx.proactive.calls) > len(timeline):
            assert ctx.proactive.calls[-1][2] == "whim"
            assert now.hour >= 9 and now - last_chat >= timedelta(minutes=10)
            assert not timeline or now - timeline[-1] >= timedelta(minutes=30)
            timeline.append(now)
            finish(ctx, "sent")
        ctx.clock.advance(60)
    for day in (15, 16, 17):
        times = [t.strftime("%H:%M") for t in timeline if t.day == day]
        assert 8 <= len(times) <= 10
        print(day, " ".join(times))


async def test_schedule_panel_reports_only_brief_time_and_opening_quota(tmp_path):
    plugin, ctx = await setup(
        tmp_path, start=local("2026-06-15", "07:00"), topics=[], max_openings_per_day=3
    )
    assert await schedule_panel(plugin) == {
        "items": [],
        "bands": [],
        "quotas": [{"label": "主动开口", "used": 0, "limit": 3}],
    }
    assert await offer(plugin, "paper", "brief") == "accepted"
    due = datetime.fromtimestamp(plugin.schedule.brief_time(ctx.clock.now()), TZ)
    before = plugin.schedule.dump()
    assert (await schedule_panel(plugin))["items"] == [
        {"at": due.strftime("%H:%M"), "label": "每日一报", "state": "planned"}
    ]
    assert plugin.schedule.dump() == before and not ctx.proactive.calls
    ctx.clock.set(due + timedelta(minutes=3))
    await tick(plugin, ctx.clock)
    ctx.clock.advance(120)
    finish(ctx, "sent")
    await tick(plugin, ctx.clock)
    plugin = load_plugin()
    await plugin.start(ctx)
    assert await schedule_panel(plugin) == {
        "items": [{"at": due.strftime("%H:%M"), "label": "每日一报", "state": "done"}],
        "bands": [],
        "quotas": [{"label": "主动开口", "used": 1, "limit": 3}],
    }
    ctx.clock.advance(24 * 3600)
    assert (await schedule_panel(plugin))["items"] == []
    assert (await schedule_panel(plugin))["quotas"][0]["used"] == 0


@pytest.mark.parametrize(
    "outcome", ["unknown", "declined", "failed", "interrupted", "superseded", "not_found"]
)
async def test_schedule_panel_brief_outcome_and_decline_retry(tmp_path, outcome):
    plugin, ctx = await setup(
        tmp_path, start=local("2026-06-15", "07:00"), topics=[], retry_after_decline_hours=[1, 1]
    )
    assert await offer(plugin, "paper", "brief") == "accepted"
    [slot] = (await schedule_panel(plugin))["items"]
    ctx.clock.set(local("2026-06-15", slot["at"]))
    await tick(plugin, ctx.clock)
    assert ctx.proactive.calls[-1][2] == "news_brief"
    finish(ctx, outcome)
    await tick(plugin, ctx.clock)
    expected = "done" if outcome == "unknown" else "skipped"
    assert (await schedule_panel(plugin))["items"] == [{**slot, "state": expected}]

    if outcome == "declined":
        ctx.clock.advance(3600)
        await tick(plugin, ctx.clock)
        assert len(ctx.proactive.calls) == 2
        assert (await schedule_panel(plugin))["items"] == [{**slot, "state": "planned"}]
        finish(ctx, "sent")
        await tick(plugin, ctx.clock)
        assert (await schedule_panel(plugin))["items"] == [{**slot, "state": "done"}]


@pytest.mark.parametrize("reason", ["limit", "paused"])
async def test_schedule_panel_brief_skipped_by_rules_and_next_day_replanned(tmp_path, reason):
    plugin, ctx = await setup(
        tmp_path, start=local("2026-06-15", "07:00"), topics=[], max_openings_per_day=1
    )
    assert await offer(plugin, "paper", "brief") == "accepted"
    [slot] = (await schedule_panel(plugin))["items"]
    if reason == "limit":
        plugin.schedule.state.openings = 1
    else:
        ctx.proactive.admission = "paused"
    ctx.clock.set(local("2026-06-15", slot["at"]))
    await tick(plugin, ctx.clock)
    assert (await schedule_panel(plugin))["items"] == [{**slot, "state": "skipped"}]
    assert (await ctx.storage.get("schedule"))["brief_panel"] == {
        "kind": "news_brief",
        "at": slot["at"],
        "state": "skipped",
    }
    ctx.clock.set(local("2026-06-16", "07:01"))
    await offer(plugin, "morning", "brief")
    panel = await schedule_panel(plugin)
    assert len(panel["items"]) == 1 and panel["items"][0]["state"] == "planned"
    assert panel["quotas"][0]["used"] == 0
    assert TARGET not in str(panel) and "morning" not in str(panel)


async def test_schedule_panel_upgrade_never_guesses_previous_brief_time(tmp_path):
    plugin, ctx = await setup(tmp_path, topics=[])
    await offer(plugin, "paper", "brief")
    saved = await ctx.storage.get("schedule")
    saved.pop("brief_panel", None)
    saved.update(brief_sent_today=True, openings=2)
    await ctx.storage.set("schedule", saved)
    ctx.clock.set(local("2026-06-15", "15:00"))
    restarted = load_plugin()
    await restarted.start(ctx)
    panel = await schedule_panel(restarted)
    assert panel["items"] == [] and panel["quotas"][0]["used"] == 2
    assert (await status(restarted))["brief_sent_today"]


async def test_schedule_panel_restores_legacy_news_before_planning_next_day(tmp_path):
    plugin, ctx = await setup(tmp_path, start=local("2026-06-15", "20:00"), topics=[])
    await offer(plugin, "paper", "brief")
    saved = await ctx.storage.get("schedule")
    saved.pop("brief_panel", None)
    [candidate] = saved["news"].values()
    del candidate["event_at"]
    del candidate["source_count"]
    await ctx.storage.set("schedule", saved)
    ctx.clock.set(local("2026-06-16", "07:00"))
    restarted = load_plugin()
    await restarted.start(ctx)
    [slot] = (await schedule_panel(restarted))["items"]
    assert slot["state"] == "planned" and slot["label"] == "每日一报"
    assert len(restarted.schedule.state.news) == 1


async def test_schedule_panel_only_shows_confirmed_morning_at_receipt_time(tmp_path):
    plugin, ctx = await setup(
        tmp_path,
        start=local("2026-06-15", "07:00"),
        morning_jitter_minutes=0,
        max_openings_per_day=1,
        topics=["good_morning", "long_silence"],
    )
    ctx.clock.set(local("2026-06-15", "09:30"))
    await tick(plugin, ctx.clock)
    assert not (await schedule_panel(plugin))["items"]
    ctx.clock.advance(130)
    finish(ctx, "sent")
    ctx.clock.advance(65)
    await tick(plugin, ctx.clock)
    [trace] = ctx.proactive.outcomes
    assert not plugin.schedule.resolve(trace, ctx.proactive.outcomes[trace], ctx.clock.now())
    ctx.clock.advance(4 * 3600)
    await tick(plugin, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    restarted = load_plugin()
    await restarted.start(ctx)
    panel = await schedule_panel(restarted)
    assert panel["items"] == [{"label": "早安", "at": "09:32", "state": "done"}]
    assert panel["quotas"] == [{"label": "主动开口", "used": 1, "limit": 1}]
    assert (await ctx.storage.get("schedule"))["opening_panel"] == [
        {"kind": "good_morning", "at": "09:32", "state": "done"}
    ]
    ctx.clock.advance(24 * 3600)
    assert (await schedule_panel(restarted))["items"] == []


@pytest.mark.parametrize("outcome", ["declined", "failed", "paused", "unknown"])
async def test_schedule_panel_omits_unconfirmed_news_attempts(tmp_path, outcome):
    plugin, ctx = await setup(tmp_path, topics=[])
    await offer(plugin, "paper", "breaking")
    if outcome == "paused":
        ctx.proactive.admission = "paused"
    await tick(plugin, ctx.clock)
    if outcome != "paused":
        finish(ctx, outcome)
        await tick(plugin, ctx.clock)
    panel = await schedule_panel(plugin)
    assert panel["items"] == []
    assert panel["quotas"][0]["used"] == int(outcome == "unknown")


async def test_schedule_panel_preserves_brief_and_latest_openings_without_capping_usage(tmp_path):
    plugin, ctx = await setup(tmp_path, start=local("2026-06-15", "07:00"), topics=[])
    await offer(plugin, "paper", "brief")
    [slot] = (await schedule_panel(plugin))["items"]
    ctx.clock.set(local("2026-06-15", slot["at"]))
    await tick(plugin, ctx.clock)
    finish(ctx, "sent")
    await tick(plugin, ctx.clock)
    ctx.clock.set(local("2026-06-15", "15:00"))
    for i in range(32):
        assert await offer(plugin, f"event-{i}", "breaking") == "accepted"
        await tick(plugin, ctx.clock)
        finish(ctx, "sent")
        await tick(plugin, ctx.clock)
        ctx.clock.advance(60)
    panel = await schedule_panel(plugin)
    assert panel["items"] == [
        {**slot, "state": "done"},
        *[{"at": f"15:{i:02}", "label": "新闻", "state": "done"} for i in range(3, 32)],
    ]
    assert panel["quotas"][0]["used"] == 33
    assert "event-" not in str(panel) and TARGET not in str(panel)


@pytest.mark.parametrize("outcome", ["sent", "unknown"])
async def test_queued_upgrade_and_breaking_receipt_are_deduplicated_after_restart(
    tmp_path, outcome
):
    p, ctx = await setup(tmp_path, topics=[], max_openings_per_day=1, max_attempts_per_day=1)
    assert await offer(p, "first", "brief") == "accepted"
    assert await offer(p, "first", "brief") == "duplicate"
    assert await offer(p, "first", "breaking") == "accepted"
    assert await offer(p, "second", "breaking") == "accepted"
    ctx.proactive.admission = "busy"
    await tick(p, ctx.clock)
    assert (await status(p))["attempts_today"] == 0
    ctx.proactive.admission = "accepted"
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.materials[-1]["events"]) == 2
    assert "可能提过" not in ctx.proactive.calls[-1][1]
    assert "只发文字" in ctx.proactive.calls[-1][1]
    assert not any(word in ctx.proactive.calls[-1][1] for word in ("漫画", "draw_comic"))
    assert ctx.proactive.calls[-1][2:] == ("news_breaking", True)
    finish(ctx, outcome)
    await tick(p, ctx.clock)
    assert (await status(p))["breaking_today"] == (await status(p))["unanswered"] == 1
    await tick(p, ctx.clock)  # 归档完成的事件
    p = load_plugin()
    await p.start(ctx)
    assert await offer(p, "first", "brief") == await offer(p, "first", "breaking") == "duplicate"
    assert await offer(p, "third", "breaking") == "accepted"
    await p.incoming(incoming(ctx.clock))
    await tick(p, ctx.clock)
    assert ctx.proactive.calls[-1][2] == "news_breaking"
    assert len(ctx.proactive.calls) == 3


@pytest.mark.parametrize("when", ["pending", "after"])
@pytest.mark.parametrize(
    "outcome", ["sent", "unknown", "declined", "failed", "interrupted", "superseded", "not_found"]
)
async def test_brief_candidate_upgrade_uses_its_actual_outcome(tmp_path, when, outcome):
    p, ctx = await setup(tmp_path, topics=[])
    assert await offer(p, "story", "brief") == "accepted"
    ctx.clock.set(local("2026-06-15", "11:00"))
    await tick(p, ctx.clock)
    assert ctx.proactive.calls[-1][2] == "news_brief"
    if when == "pending":
        assert await offer(p, "story", "breaking") == "accepted"
        await tick(p, ctx.clock)
        assert len(ctx.proactive.calls) == 1
        p = load_plugin()
        await p.start(ctx)
    finish(ctx, outcome)
    if when == "after":
        await tick(p, ctx.clock)
        await tick(p, ctx.clock)
        assert await offer(p, "story", "breaking") == "accepted"
    await tick(p, ctx.clock)
    mentioned = outcome in {"sent", "unknown"}
    assert ("可能提过" in ctx.proactive.calls[-1][1]) == mentioned
    assert ctx.proactive.materials[-1]["events"][0].get("possibly_mentioned", False) == mentioned
    assert ctx.proactive.calls[-1][2] == "news_breaking"
    assert (await status(p))["brief_sent_today"] == mentioned
    assert (await status(p))["openings_today"] == int(mentioned)
    assert await offer(p, "story", "breaking") == "duplicate"
    assert await offer(p, "story", "brief") == "duplicate"


@pytest.mark.parametrize("kind", ["private", "group"])
async def test_breaking_waits_for_visible_owner_speech_even_during_companion_rest(tmp_path, kind):
    p, ctx = await setup(tmp_path, start=local("2026-06-15", "02:00"), topics=[])
    await offer(p, "night", "breaking")
    await p.incoming(incoming(ctx.clock, actor="member", kind="group"))
    await tick(p, ctx.clock)
    assert (await status(p))["waiting_for_daylight"] == 1 and not ctx.proactive.calls
    ctx.clock.advance(60)
    await p.incoming(incoming(ctx.clock, kind=kind))
    await tick(p, ctx.clock)
    assert (await status(p))["waiting_for_daylight"] == 0
    assert ctx.proactive.calls[-1][2] == "news_breaking"


async def test_breaking_always_at_night_bypasses_backoff_gap_and_daily_limits(tmp_path):
    p, ctx = await setup(
        tmp_path,
        start=local("2026-06-15", "02:00"),
        topics=[],
        breaking_at_night="always",
        max_attempts_per_day=1,
        max_openings_per_day=1,
    )
    for key in ("alpha", "beta"):
        assert await offer(p, key, "breaking") == "accepted"
        await tick(p, ctx.clock)
        finish(ctx, "sent")
        await tick(p, ctx.clock)
        ctx.clock.advance(60)
    row = await status(p)
    assert row["unanswered"] == row["breaking_today"] == row["openings_today"] == 2


async def test_daily_brief_waits_for_chat_and_unanswered_backoff_limits_material_and_expires(
    tmp_path,
):
    p, ctx = await setup(tmp_path, topics=[], backoff_minutes=[120])
    for index in range(7):
        assert await offer(p, f"brief-{index}", "brief") == "accepted"
    await offer(p, "early", "breaking")
    await tick(p, ctx.clock)
    finish(ctx, "sent")
    await tick(p, ctx.clock)
    ctx.clock.set(local("2026-06-15", "11:00"))
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    ctx.clock.set(local("2026-06-15", "12:00"))
    await p.incoming(incoming(ctx.clock))
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 1
    ctx.clock.advance(600)
    ctx.proactive.admission = "paused"
    await tick(p, ctx.clock)
    assert (await status(p))["attempts_today"] == 1
    ctx.proactive.admission = "accepted"
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.materials[-1]["events"]) == 5
    _, instruction, reason, tools = ctx.proactive.calls[-1]
    assert (reason, tools) == ("news_brief", True)
    assert all(
        phrase in instruction
        for phrase in (
            "如果能用 draw_comic",
            "“漫画角色表”里写着 self 可用",
            "否则照常只发文字",
            "主角",
            "出场",
            "简短台词",
            "事实和链接",
            "不画真人长相",
            "每页讲一条新闻",
            "播报的场景每次换一个",
            "continues",
        )
    )
    assert all(
        word in ctx.proactive.calls[-1][1] for word in ("一到两件", "不说", "亲身", "来源", "原文")
    )
    finish(ctx, "declined")
    ctx.clock.advance(60)
    await tick(p, ctx.clock)
    assert not (await status(p))["brief_sent_today"]
    ctx.clock.set(local("2026-06-15", "14:00"))
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 3


async def test_news_three_day_timeline(tmp_path):
    p, ctx = await setup(
        tmp_path,
        start=local("2026-06-15", "00:00"),
        topics=["good_morning"],
        morning_jitter_minutes=0,
    )
    model, channel = TimelineModel(ctx), TimelineChannel(ctx)
    offers = {
        (15, "08:30"): ("paper", "brief"),
        (15, "11:55"): ("release", "breaking"),
        (16, "02:10"): ("awake", "breaking"),
        (17, "02:10"): ("asleep", "breaking"),
        (17, "03:00"): ("asleep-second", "breaking"),
    }
    waits = {}
    timeline = []
    for minute in range(3 * 24 * 60):
        now = ctx.clock.now().astimezone(TZ)
        slot = (now.day, now.strftime("%H:%M"))
        if slot == (15, "08:30"):
            assert (
                await offer(p, "old", "brief", at=now - timedelta(days=2), source_count=6)
                == "accepted"
            )
        if slot == (16, "02:00"):
            await p.incoming(incoming(ctx.clock, kind="group"))
        if slot in offers:
            key, tier = offers[slot]
            assert await offer(p, key, tier) == "accepted"
            if tier == "brief":
                waits[key] = "等待早安后的随机简报时间"
            elif not p.schedule.breaking_ready(now):
                waits[key] = "主人休息且最近30分钟未发言，等休息结束"
            else:
                waits[key] = "主人刚在群里发言" if slot[0] == 16 else "白天直接说"
        count = len(ctx.proactive.calls)
        await tick(p, ctx.clock)
        if count != len(ctx.proactive.calls):
            _, topic, reason, tools = ctx.proactive.calls[-1]
            trace = f"{count + 1:032x}"
            material = ctx.proactive.materials[-1]
            request = topic + "\n" + json.dumps(material, ensure_ascii=False)
            ctx.proactive.outcomes[trace] = await model_outcome(
                ctx.clock, model, channel, trace, request, "sent"
            )
            assert tools and ctx.proactive.outcomes[trace].status == "sent"
            if material:
                for row in material["events"]:
                    key = row["title"].split()[-1]
                    timeline.append((key, reason, now.strftime("%m-%d %H:%M"), waits[key]))
        ctx.clock.advance(60)
    assert {r[0] for r in timeline} == {v[0] for v in offers.values()}
    assert [r[2] for r in timeline[1:]] == [
        "06-15 11:55",
        "06-16 02:10",
        "06-17 08:00",
        "06-17 08:00",
    ]
    assert "06-15 10:00" <= timeline[0][2] <= "06-15 11:00"
    assert len(channel.sent) == len(model.requests) == len(ctx.proactive.calls)
    for row in timeline:
        print(" | ".join(row))


async def test_daily_brief_ranks_fresh_events_and_retires_old_candidates(tmp_path):
    now = local("2026-06-15", "12:00")
    p, ctx = await setup(tmp_path, topics=[], start=now)
    # Put the least popular and the expired item first in persistent order.
    candidates = [
        ("last", 1, 0),
        ("old", 8, 24 * 60 + 1),
        ("older", 2, 90),
        ("edge", 4, 24 * 60),
        ("newer", 2, 80),
        ("popular", 5, 100),
        ("third", 3, 20),
    ]
    for key, count, minutes in candidates:
        assert (
            await offer(p, key, "brief", at=now - timedelta(minutes=minutes), source_count=count)
            == "accepted"
        )
    # Restart from a schedule written before ranking metadata was stored in it.
    saved = await ctx.storage.get("schedule")
    for item in saved["news"].values():
        item.pop("event_at", None)
        item.pop("source_count", None)
    await ctx.storage.set("schedule", saved)
    p = load_plugin()
    await p.start(ctx)
    await tick(p, ctx.clock)
    assert [e["title"].split()[-1] for e in ctx.proactive.materials[-1]["events"]] == [
        "popular",
        "edge",
        "third",
        "newer",
        "older",
    ]
    assert len(p.schedule.state.news) == 6
    assert await offer(p, "old", "brief") == "duplicate"


@pytest.mark.parametrize("outcome,wait", [("failed", 30), ("interrupted", 30), ("declined", 60)])
async def test_breaking_retry_is_per_event_and_other_news_can_go_first(tmp_path, outcome, wait):
    p, ctx = await setup(tmp_path, topics=[], retry_after_decline_hours=[1, 1])
    await offer(p, "held", "breaking")
    await tick(p, ctx.clock)
    finish(ctx, outcome)
    await tick(p, ctx.clock)
    await offer(p, "other", "breaking")
    await tick(p, ctx.clock)
    assert [r["title"] for r in ctx.proactive.materials[-1]["events"]] == ["演示新闻 other"]
    finish(ctx, "sent")
    ctx.clock.advance(wait * 60 - 1)
    await tick(p, ctx.clock)
    assert len(ctx.proactive.calls) == 2
    ctx.clock.advance(1)
    await tick(p, ctx.clock)
    assert [r["title"] for r in ctx.proactive.materials[-1]["events"]] == ["演示新闻 held"]


async def test_uncertain_submit_without_trace_never_replays_its_brief(tmp_path):
    p, ctx = await setup(tmp_path, topics=[])
    await offer(p, "story", "brief")
    ctx.clock.set(local("2026-06-15", "11:00"))
    opening = p.schedule.next_topic(ctx.clock.now())
    p.schedule.reserve(opening, ctx.clock.now())
    await p.save()
    p = load_plugin()
    await p.start(ctx)
    await offer(p, "other", "brief")
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls and not (await status(p))["brief_sent_today"]
    assert await offer(p, "story", "breaking") == "accepted"
    await tick(p, ctx.clock)
    assert "可能提过" in ctx.proactive.calls[-1][1]


async def test_news_material_expires_and_old_schedule_still_accepts_offers(tmp_path):
    p, ctx = await setup(tmp_path, topics=[])
    # 老版本的状态里只有节奏和普通话题，不含新闻字段。
    saved = await ctx.storage.get("schedule")
    for field in (
        "news",
        "owner_seen_at",
        "greeting_sent_at",
        "brief_delay_minutes",
        "breaking_today",
        "brief_sent_today",
        "brief_unconfirmed_today",
    ):
        del saved[field]
    await ctx.storage.set("schedule", saved)
    p = load_plugin()
    await p.start(ctx)
    assert (await p.service("offer", {}))["status"] == "unavailable"
    await offer(p, "aged", "brief")
    ctx.clock.advance(7 * 24 * 3600)
    await tick(p, ctx.clock)
    assert not ctx.proactive.calls and not p.schedule.state.news
    assert not any(key.endswith(".brief") for key in await ctx.storage.keys("news."))
    assert await offer(p, "aged", "brief") == "duplicate"
    assert await offer(p, "aged", "breaking") == "accepted"
    await tick(p, ctx.clock)
    assert "可能提过" not in ctx.proactive.calls[-1][1]
