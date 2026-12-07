import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from clytie.sdk import ProactiveOutcome
from clytie.sdk.testing import FakeContext, MockClock

ROOT = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=8))


async def setup(tmp_path, **config):
    spec = importlib.util.spec_from_file_location("social_feed_test", ROOT / "plugin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = FakeContext(
        root=tmp_path,
        plugin_id="social-feed",
        permissions=["feed.submit"],
        clock=MockClock(datetime(2000, 1, 2, tzinfo=TZ), local_tz=TZ),
        config={"chances_per_day": 0, "comic_days_per_week": 0, **config},
    )
    plugin = module.Plugin()
    await plugin.start(ctx)
    return plugin, ctx


async def status(plugin):
    return (await plugin.status({}))["json"]


async def schedule_panel(plugin):
    manifest = json.loads((ROOT / "plugin.json").read_text("utf-8"))["contributes"]
    path = "/plugins/social-feed/panels/schedule"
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


async def test_schedule_panel_local_time_comic_day_overnight_band_and_quota(tmp_path):
    plugin, ctx = await setup(
        tmp_path,
        chances_per_day=1,
        comic_days_per_week=7,
        active_hours={"from": "21:00", "to": "02:00"},
        max_daily=4,
    )
    ctx.feed.sent_today = 2
    before = await status(plugin)
    labels = {"minimum": "保底动态", "chance": "想发就发", "comic": "小剧场"}
    assert await schedule_panel(plugin) == {
        "items": [
            {
                "at": datetime.fromisoformat(slot["at"]).astimezone(TZ).strftime("%H:%M"),
                "label": labels[slot["kind"]],
                "state": "planned",
            }
            for slot in before["schedule"]
        ],
        "bands": [{"start": "21:00", "end": "02:00", "label": "小剧场日 · 活跃时间"}],
        "quotas": [{"label": "动态", "used": 2, "limit": 4}],
    }
    assert before == await status(plugin) and not ctx.feed.calls


@pytest.mark.parametrize("reason", ["sent", "limit", "paused", "inactive"])
async def test_schedule_panel_remembers_outcome_until_local_midnight(tmp_path, reason):
    plugin, ctx = await setup(tmp_path, min_daily=0, chances_per_day=1, max_daily=2)
    if reason == "limit":
        ctx.feed.sent_today = 2
    if reason == "paused":
        ctx.feed.admission = "paused"
    [slot] = (await schedule_panel(plugin))["items"]
    if reason == "inactive":
        ctx.clock.set(datetime(2000, 1, 2, 23, 30, tzinfo=TZ))
        await plugin.on_tick(None)
    else:
        await next_tick(plugin, ctx)
    if reason == "sent":
        [trace] = ctx.feed.outcomes
        ctx.feed.outcomes[trace] = ProactiveOutcome(status="sent", sent_at=ctx.clock.now())
        ctx.feed.sent_today = 1
        await plugin.on_tick(None)
    restarted = type(plugin)()
    await restarted.start(ctx)
    expected = "done" if reason == "sent" else "skipped"
    panel = await schedule_panel(restarted)
    assert panel["items"] == [{**slot, "state": expected}]
    assert panel["quotas"][0]["used"] == ctx.feed.sent_today
    assert "trace" not in str(panel) and "topic" not in str(panel)
    ctx.clock.set(datetime(2000, 1, 3, tzinfo=TZ))
    [tomorrow] = (await schedule_panel(restarted))["items"]
    assert tomorrow["state"] == "planned"


@pytest.mark.parametrize(
    "outcome", ["unknown", "declined", "failed", "interrupted", "superseded", "not_found"]
)
async def test_schedule_panel_feed_outcome(tmp_path, outcome):
    plugin, ctx = await setup(tmp_path, min_daily=0, chances_per_day=1, max_daily=2)
    [slot] = (await schedule_panel(plugin))["items"]
    await next_tick(plugin, ctx)
    [trace] = ctx.feed.outcomes
    ctx.feed.outcomes[trace] = ProactiveOutcome(status=outcome)
    await plugin.on_tick(None)
    expected = "done" if outcome == "unknown" else "skipped"
    assert (await schedule_panel(plugin))["items"] == [{**slot, "state": expected}]


async def test_schedule_panel_upgrade_only_keeps_future_slots_and_existing_counts(tmp_path):
    plugin, ctx = await setup(tmp_path, chances_per_day=2)
    old = await ctx.storage.get("schedule")
    old.pop("panel", None)
    old["submitted"] = 1
    ctx.feed.sent_today = 1
    await ctx.storage.set("schedule", old)
    ctx.clock.set(plugin.at(old["schedule"][0]) + timedelta(seconds=1))
    restarted = type(plugin)()
    await restarted.start(ctx)
    panel = await schedule_panel(restarted)
    assert len(panel["items"]) == 2 and all(i["state"] == "planned" for i in panel["items"])
    assert panel["quotas"][0]["used"] == 1
    assert (await status(restarted))["schedule"] == old["schedule"]
    assert (await status(restarted))["submitted_today"] == 1


async def next_tick(plugin, ctx):
    at = datetime.fromisoformat((await status(plugin))["next_at"])
    ctx.clock.set(at)
    await plugin.on_tick(None)
    return at


@pytest.mark.parametrize("already_sent", [0, 1])
async def test_minimum_two_counts_owner_posts_and_spaces_successes(tmp_path, already_sent):
    plugin, ctx = await setup(tmp_path, min_daily=2)
    ctx.feed.sent_today = already_sent
    ctx.feed.last_sent_at = ctx.clock.now() if already_sent else None
    first = await next_tick(plugin, ctx)
    assert first.astimezone(TZ).hour in range(10, 17)
    for index in range(2 - already_sent):
        trace = list(ctx.feed.outcomes)[-1]
        ctx.feed.outcomes[trace] = ProactiveOutcome(status="sent", sent_at=ctx.clock.now())
        ctx.feed.sent_today += 1
        ctx.feed.last_sent_at = ctx.clock.now()
        await plugin.on_tick(None)
        if ctx.feed.sent_today < 2:
            assert await next_tick(plugin, ctx) == first + timedelta(minutes=120)
    result = await status(plugin)
    assert result["submitted_today"] == 2 - already_sent
    assert result["next_at"] is None
    assert all(call["tools"] is True for call in ctx.feed.calls)


@pytest.mark.parametrize("outcome", ["busy", "paused", "failed", "declined"])
async def test_guarantee_retries_until_end_of_active_hours(tmp_path, outcome):
    plugin, ctx = await setup(
        tmp_path, active_hours={"from": "10:00", "to": "11:10"}, retry_minutes=30
    )
    ctx.feed.admission = outcome if outcome in {"busy", "paused"} else "accepted"
    while (await status(plugin))["next_at"]:
        at = await next_tick(plugin, ctx)
        if ctx.feed.admission == "accepted":
            trace = list(ctx.feed.outcomes)[-1]
            ctx.feed.outcomes[trace] = ProactiveOutcome(status=outcome)
            await plugin.on_tick(None)
        following = (await status(plugin))["next_at"]
        if following:
            assert datetime.fromisoformat(following) == at + timedelta(minutes=30)
    assert len(ctx.feed.calls) in {2, 3}
    assert (await status(plugin))["declined_today"] == (
        len(ctx.feed.calls) if outcome == "declined" else 0
    )


@pytest.mark.parametrize("reason", ["gap", "max", "minimum_met"])
async def test_existing_posts_suppress_scheduled_opportunity(tmp_path, reason):
    plugin, ctx = await setup(
        tmp_path,
        min_daily=int(reason == "minimum_met"),
        chances_per_day=int(reason != "minimum_met"),
        max_daily=2,
    )
    ctx.feed.sent_today = 2 if reason == "max" else 1
    ctx.clock.set(datetime.fromisoformat((await status(plugin))["next_at"]))
    ctx.feed.last_sent_at = (
        ctx.clock.now() if reason == "gap" else ctx.clock.now() - timedelta(hours=5)
    )
    await plugin.on_tick(None)
    assert not ctx.feed.calls


async def test_restart_preserves_future_plan_and_skips_past_slots(tmp_path):
    plugin, ctx = await setup(tmp_path, chances_per_day=4)
    plan = (await status(plugin))["schedule"]
    assert len(plan) == 5
    times = sorted(datetime.fromisoformat(item["at"]) for item in plan)
    ctx.clock.set(times[2] + timedelta(seconds=1))
    restarted = type(plugin)()
    await restarted.start(ctx)
    await restarted.on_tick(None)
    assert not ctx.feed.calls
    assert (await status(restarted))["schedule"] == plan
    assert datetime.fromisoformat((await status(restarted))["next_at"]) == times[3]


async def test_config_rejects_inverted_limits(tmp_path):
    plugin, _ = await setup(tmp_path, min_daily=3, max_daily=2)
    assert (await status(plugin))["configuration_error"]


@pytest.mark.parametrize(
    "setting",
    [
        {"min_daily": 4},
        {"min_daily": 2, "max_daily": 1},
        {"min_daily": 3, "max_daily": 2},
        {"comic_days_per_week": -1},
        {"comic_days_per_week": 8},
        {"main_days_per_week": -1},
        {"main_days_per_week": 8},
        {"comic_genres": [""]},
        {"comic_genres": ["花" * 31]},
        {"comic_genres": ["纸船"] * 21},
        {"comic_window": {"start": "14:00"}},
        {"comic_window": {"start": "10:00", "end": "24:00"}},
        {"topics": {"main": ""}},
        {"topics": {"main": "花" * 301}},
        {"topics": {"comic": ""}},
        {"topics": {"comic": "花" * 301}},
        {"chances_per_day": -1},
        {"max_daily": 21},
        {"retry_minutes": 29},
        {"min_gap_minutes": 721},
        {"active_hours": {"from": "25:00"}},
        {"topics": {"chance": ""}},
    ],
)
def test_manifest_checks_config_ranges(setting):
    manifest = json.loads((ROOT / "plugin.json").read_text("utf-8"))
    assert not Draft202012Validator(manifest["config"]).is_valid(setting)


async def test_weekly_comic_days_and_restart(tmp_path):
    plugin, ctx = await setup(tmp_path, comic_days_per_week=3, min_daily=0)
    sunday = await status(plugin)
    assert sunday["comic_days"] == ["2000-01-02"]
    assert sunday["comic_at"] == sunday["next_at"]
    ctx.clock.set(datetime.fromisoformat(sunday["comic_at"]) + timedelta(seconds=1))
    restarted = type(plugin)()
    await restarted.start(ctx)
    assert (await status(restarted))["next_at"] is None
    assert (await status(restarted))["comic_at"] == sunday["comic_at"]
    ctx.clock.set(datetime(2000, 1, 3, tzinfo=TZ))
    days = (await status(restarted))["comic_days"]
    assert len(set(days)) == 3 and min(days) >= "2000-01-03" and max(days) <= "2000-01-09"
    ctx.clock.advance(24 * 3600)
    assert (await status(restarted))["comic_days"] == days


@pytest.mark.parametrize("admission", ["busy", "paused"])
async def test_comic_retries_once_then_declines(tmp_path, admission):
    plugin, ctx = await setup(
        tmp_path,
        comic_days_per_week=7,
        min_daily=0,
        retry_minutes=30,
        topics={"comic": "虚构纸船剧场"},
        comic_genres=[],
    )
    # Keep both attempts inside the active window.
    first = datetime(2000, 1, 2, 11, tzinfo=TZ)
    plugin.state["queue"] = [{"kind": "comic", "at": first.isoformat()}]
    ctx.feed.admission = admission
    await next_tick(plugin, ctx)
    assert datetime.fromisoformat((await status(plugin))["next_at"]) == first + timedelta(
        minutes=30
    )
    ctx.feed.admission = "accepted"
    await next_tick(plugin, ctx)
    ctx.feed.outcomes[list(ctx.feed.outcomes)[-1]] = ProactiveOutcome(status="declined")
    await plugin.on_tick(None)
    assert (await status(plugin))["next_at"] is None
    assert len(ctx.feed.calls) == 2
    assert all(call["tools"] and call["topic"] == "虚构纸船剧场" for call in ctx.feed.calls)


@pytest.mark.parametrize("hour, sent, delayed", [(11, 1, True), (22, 1, False), (11, 5, False)])
async def test_comic_respects_gap_active_window_and_daily_cap(tmp_path, hour, sent, delayed):
    plugin, ctx = await setup(tmp_path, comic_days_per_week=7, min_daily=0)
    instant = datetime(2000, 1, 2, hour, tzinfo=TZ)
    plugin.state["queue"] = [{"kind": "comic", "at": instant.isoformat()}]
    ctx.clock.set(instant)
    ctx.feed.sent_today = sent
    ctx.feed.last_sent_at = instant
    await plugin.on_tick(None)
    assert not ctx.feed.calls
    following = (await status(plugin))["next_at"]
    if delayed:
        assert datetime.fromisoformat(following) == instant + timedelta(hours=2)
    else:
        assert following is None


async def test_comic_disabled(tmp_path):
    plugin, _ = await setup(tmp_path, min_daily=0)
    state = await status(plugin)
    assert state["comic_days"] == [] and state["comic_at"] is None and not state["schedule"]


def test_main_settings_are_owner_only_and_grouped():
    manifest = json.loads((ROOT / "plugin.json").read_text("utf-8"))
    schema = manifest["config"]
    assert manifest["version"] == "0.5.0"
    assert Draft202012Validator(schema).is_valid(
        {
            "main_days_per_week": 7,
            "comic_genres": ["纸船", "风筝"],
            "comic_window": {"start": "19:00", "end": "22:00"},
            "topics": {"main": "虚构连载"},
        }
    )
    groups = {g["title"]: g["keys"] for g in schema["x-ui"]["groups"]}
    assert "main_days_per_week" in groups["每天发几条"]
    assert "comic_window" in groups["什么时候发"]
    assert {"comic_genres", "topics"} <= set(groups["话题"])
    properties = schema["properties"]
    assert properties["main_days_per_week"]["default"] == 0
    assert "default" not in properties["comic_window"]
    for key in ("main_days_per_week", "comic_window", "comic_genres", "topics"):
        assert "x-companion" not in str(properties[key])


@pytest.mark.parametrize("comic, main", [(6, 5), (2, 5), (0, 7), (7, 0)])
async def test_main_days_subset_capped_and_persisted(tmp_path, comic, main):
    plugin, ctx = await setup(
        tmp_path, comic_days_per_week=comic, main_days_per_week=main, min_daily=0
    )
    sunday = await status(plugin)
    assert len(sunday["main_days"]) == min(comic, main, 1)
    ctx.clock.set(datetime(2000, 1, 3, tzinfo=TZ))
    monday = await status(plugin)
    assert len(set(monday["main_days"])) == min(comic, main)
    assert set(monday["main_days"]) <= set(monday["comic_days"])
    restarted = type(plugin)()
    await restarted.start(ctx)
    assert await status(restarted) == monday


async def test_changed_comic_count_caps_main_days_and_keeps_schedule_consistent(tmp_path):
    plugin, ctx = await setup(tmp_path, comic_days_per_week=7, main_days_per_week=5, min_daily=0)
    ctx.clock.set(datetime(2000, 1, 3, tzinfo=TZ))
    await status(plugin)
    for count in (2, 0, 7):
        ctx.config = {**ctx.config, "comic_days_per_week": count}
        plugin = type(plugin)()
        await plugin.start(ctx)
        state = await status(plugin)
        assert len(state["comic_days"]) == count
        assert len(state["main_days"]) == min(count, 5)
        assert set(state["main_days"]) <= set(state["comic_days"])
        today = "2000-01-03" in state["comic_days"]
        assert bool(state["comic_at"]) == bool(state["next_at"]) == today
        assert len(state["schedule"]) == int(today)


async def test_main_day_uses_custom_topic_without_genre(tmp_path):
    plugin, ctx = await setup(
        tmp_path,
        min_daily=0,
        comic_days_per_week=7,
        main_days_per_week=1,
        comic_genres=["风筝"],
        topics={"main": "画纸船的下一话。"},
    )
    await next_tick(plugin, ctx)
    assert ctx.feed.calls == [{"topic": "画纸船的下一话。", "reason": "comic", "tools": True}]


async def test_genres_do_not_repeat_across_restart_and_week_change(tmp_path):
    plugin, ctx = await setup(
        tmp_path,
        min_daily=0,
        comic_days_per_week=7,
        comic_genres=["风筝", "风筝", "纸船"],
        topics={"comic": "画番外。"},
    )
    for day in range(2, 8):
        ctx.clock.set(datetime(2000, 1, day, tzinfo=TZ))
        plugin = type(plugin)()
        await plugin.start(ctx)
        await next_tick(plugin, ctx)
    topics = [call["topic"] for call in ctx.feed.calls]
    assert set(topics) == {"画番外。这次可以试试：风筝", "画番外。这次可以试试：纸船"}
    assert all(a != b for a, b in zip(topics, topics[1:]))
    assert "纸船" not in str(await status(plugin))


async def test_empty_genres_preserve_topic(tmp_path):
    plugin, ctx = await setup(
        tmp_path, min_daily=0, comic_days_per_week=7, comic_genres=[], topics={"comic": "画番外。"}
    )
    await next_tick(plugin, ctx)
    assert ctx.feed.calls[0]["topic"] == "画番外。"


@pytest.mark.parametrize("genres", [["风筝"], ["风筝", "风筝"]])
async def test_single_distinct_genre_is_used_every_time(tmp_path, genres):
    plugin, ctx = await setup(
        tmp_path, min_daily=0, comic_days_per_week=7, comic_genres=genres, topics={"comic": "画。"}
    )
    await next_tick(plugin, ctx)
    ctx.clock.set(datetime(2000, 1, 3, tzinfo=TZ))
    await next_tick(plugin, ctx)
    assert [call["topic"] for call in ctx.feed.calls] == ["画。这次可以试试：风筝"] * 2


async def test_default_genres_preserve_legacy_schedule_and_empty_list_wording(tmp_path):
    schema = json.loads((ROOT / "plugin.json").read_text("utf-8"))["config"]["properties"]
    genres = ["冒险探索", "悬疑解谜", "比赛对决", "节日活动", "某个角色的单人故事", "日常小事"]
    assert schema["comic_genres"]["default"] == genres
    original = (
        "你有点想画个小剧场发到动态。可以是独立的短篇，也可以接着画你的连载；没什么想画的就不画。"
    )
    plans = []
    for options in ({}, {"comic_genres": []}):
        plugin, ctx = await setup(tmp_path, min_daily=0, comic_days_per_week=3, **options)
        first = await status(plugin)
        assert first["main_days"] == [] and len(first["schedule"]) == 1
        await next_tick(plugin, ctx)
        [call] = ctx.feed.calls
        if options:
            assert call["topic"] == original
        else:
            assert call["topic"] in [original + "这次可以试试：" + genre for genre in genres]
        ctx.clock.set(datetime(2000, 1, 3, tzinfo=TZ))
        monday = await status(plugin)
        plans.append((first["schedule"], monday["comic_days"], monday["schedule"]))
    assert plans[0] == plans[1]


async def test_upgrade_keeps_comic_slot_and_selects_main_days(tmp_path):
    plugin, ctx = await setup(tmp_path, min_daily=0, comic_days_per_week=7)
    old = await ctx.storage.get("schedule")
    old.pop("main_days", None)
    await ctx.storage.set("schedule", old)
    ctx.config = {**ctx.config, "main_days_per_week": 1}
    restarted = type(plugin)()
    await restarted.start(ctx)
    state = await status(restarted)
    assert state["main_days"] == old["comic_days"]
    assert state["schedule"] == old["schedule"]
    await next_tick(restarted, ctx)
    assert ctx.feed.calls[0]["topic"] == (
        "今天是你的主线更新日。接着画主线的下一话，发到动态；"
        "主线已经完结或者没有主线，就画一个番外。没想好就不画。"
    )


@pytest.mark.parametrize(
    "active, window, valid",
    [
        (("10:00", "23:00"), ("10:00", "23:00"), True),
        (("10:00", "23:00"), ("09:59", "17:00"), False),
        (("10:00", "23:00"), ("15:00", "23:01"), False),
        (("10:00", "23:00"), ("15:00", "15:00"), False),
        (("10:00", "23:00"), ("17:00", "15:00"), False),
        (("21:00", "02:00"), ("23:59", "00:01"), True),
        (("21:00", "02:00"), ("00:30", "01:00"), True),
        (("21:00", "02:00"), ("01:00", "22:00"), False),
        (("21:00", "02:00"), ("21:00", "02:01"), False),
    ],
)
async def test_comic_window_must_fit_active_hours(tmp_path, active, window, valid):
    plugin, ctx = await setup(
        tmp_path,
        comic_days_per_week=7,
        min_daily=0,
        active_hours={"from": active[0], "to": active[1]},
        comic_window={"start": window[0], "end": window[1]},
    )
    state = await status(plugin)
    if not valid:
        assert state["configuration_error"] == "invalid_configuration"
        await plugin.on_tick(None)
        assert not ctx.feed.calls
        return
    assert state["configuration_error"] is None
    wall = datetime.fromisoformat(state["comic_at"]).astimezone(TZ).strftime("%H:%M")
    start, end = window
    assert (start <= wall < end) if start < end else (start <= wall or wall < end)


@pytest.mark.parametrize("reason", ["gap", "busy", "paused", "late_tick"])
async def test_comic_window_excludes_end_even_on_deferral(tmp_path, reason):
    plugin, ctx = await setup(
        tmp_path,
        comic_days_per_week=7,
        min_daily=0,
        comic_window={"start": "19:00", "end": "19:01"},
    )
    instant = datetime(2000, 1, 2, 19, tzinfo=TZ)
    assert datetime.fromisoformat((await status(plugin))["next_at"]) == instant
    if reason == "gap":
        ctx.feed.last_sent_at = instant - timedelta(minutes=119)
        ctx.feed.sent_today = 1
    elif reason in {"busy", "paused"}:
        ctx.feed.admission = reason
    ctx.clock.set(instant + timedelta(minutes=int(reason == "late_tick")))
    await plugin.on_tick(None)
    assert (await status(plugin))["next_at"] is None
    assert len(ctx.feed.calls) == int(reason in {"busy", "paused"})


async def test_changed_window_only_replans_unconsumed_comic_slot(tmp_path):
    plugin, ctx = await setup(
        tmp_path,
        comic_days_per_week=7,
        chances_per_day=2,
        comic_window={"start": "18:00", "end": "18:01"},
    )
    daily = [s for s in (await status(plugin))["schedule"] if s["kind"] != "comic"]
    ctx.config = {**ctx.config, "comic_window": {"start": "19:00", "end": "19:01"}}
    restarted = type(plugin)()
    await restarted.start(ctx)
    state = await status(restarted)
    assert [s for s in state["schedule"] if s["kind"] != "comic"] == daily
    assert datetime.fromisoformat(state["comic_at"]) == datetime(2000, 1, 2, 19, tzinfo=TZ)
    ctx.clock.set(datetime(2000, 1, 2, 19, 5, tzinfo=TZ))
    await restarted.start(ctx)
    ctx.config = {**ctx.config, "comic_window": {"start": "20:00", "end": "20:01"}}
    await restarted.start(ctx)
    assert all(slot["kind"] != "comic" for slot in restarted.state["queue"])


async def test_default_genre_stays_same_on_retry_after_restart(tmp_path):
    plugin, ctx = await setup(tmp_path, comic_days_per_week=7, min_daily=0, retry_minutes=30)
    first = datetime(2000, 1, 2, 11, tzinfo=TZ)
    plugin.state["queue"] = [{"kind": "comic", "at": first.isoformat()}]
    ctx.feed.admission = "busy"
    await next_tick(plugin, ctx)
    restarted = type(plugin)()
    await restarted.start(ctx)
    ctx.feed.admission = "accepted"
    assert await next_tick(restarted, ctx) == first + timedelta(minutes=30)
    assert len(ctx.feed.calls) == 2 and ctx.feed.calls[0] == ctx.feed.calls[1]
    assert "这次可以试试：" in ctx.feed.calls[0]["topic"]


@pytest.mark.parametrize("late_tick", [False, True])
async def test_overnight_comic_deferral_cannot_jump_to_next_window(tmp_path, late_tick):
    plugin, ctx = await setup(
        tmp_path,
        min_daily=0,
        comic_days_per_week=7,
        min_gap_minutes=240,
        active_hours={"from": "12:00", "to": "11:00"},
        comic_window={"start": "13:00", "end": "10:00"},
    )
    first = datetime(2000, 1, 2, 9, 30, tzinfo=TZ)
    plugin.state["queue"] = [{"kind": "comic", "at": first.isoformat()}]
    ctx.feed.last_sent_at = first
    ctx.feed.sent_today = 1
    ctx.clock.set(first + timedelta(hours=4 if late_tick else 0))
    await plugin.on_tick(None)
    assert not ctx.feed.calls
    assert (await status(plugin))["next_at"] is None
