"""总览与告示牌使用虚构的离线实例和模拟时钟。"""

import json
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from jsonschema import Draft202012Validator

from clytie.api.auth import APIError
from clytie.api.management import Management
from clytie.api.operations import companion_operation
from clytie.backup.repository import INDEX
from clytie.config import load_home
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import read, write
from clytie.supervisor.service import SampleTime, Supervisor

from .host_helpers import plugin
from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_config import ROOT, make_home, write_yaml
from .test_storage_agent_lifecycle import ready_runtime
from .test_supervisor_runtime import FakeNotifier

CID = "companion_a"
OVERVIEW = "/companions/<cid>/overview"


def validate(name, value):
    path = ROOT / "schemas/api" / f"{name}.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(value)


def management(home, clock):
    svc = Supervisor(home, [CID], None, clock)
    svc.rows[CID] = {"state": "stopped", "channels": {}}
    return Management(svc, load_home(home))


async def board(api):
    result = await api.call("/board", {}, {}, {}, "GET")
    validate("board", result)
    return result["items"]


async def test_board_current_actions_and_resolutions(tmp_path):
    home, _, _, config = make_home(tmp_path)
    permissions = ["appearance.read", "media.inbound.read"]
    plugin(home, "fake-tool", permissions=permissions)
    path = home / "companions" / CID / "companion.yaml"
    config["plugins"]["fake-tool"] = {"enabled": True, "config": {}}
    write_yaml(path, config)
    api = management(home, MockClock())
    svc = api.svc
    svc.problems = {
        f"blocked:{CID}:config_invalid": "fictional-secret",
        f"restart_stopped:{CID}": "fictional-secret",
        f"auth_invalid:{CID}:fake-channel": "fictional-secret",
        f"quota_exhausted:{CID}": "fictional-secret",
    }
    await svc.notifications.update(svc.problems)
    api.unsaved[CID] = 0
    svc.board.config_result(CID, "fake-tool", "saved_not_applied")
    items = await board(api)
    kinds = {
        "blocked",
        "restart_stopped",
        "auth_invalid",
        "quota_exhausted",
        "applied_not_saved",
        "saved_not_applied",
        "undelivered",
        "plugin_permission_pending",
    }
    assert {item["kind"] for item in items} == kinds
    assert len(items) == len(kinds)
    assert "fictional-secret" not in json.dumps(items)
    for item in items:
        assert item["level"] == "act"
        if item["kind"] == "plugin_permission_pending":
            assert item["action"] == {"type": "plugin", "plugin": "fake-tool"}
        elif item["kind"] in {"blocked", "restart_stopped", "saved_not_applied"}:
            assert item["action"] == {"type": "restart"}
        else:
            assert item["action"] == {"type": "cli", "command": "clytie supervisor status"}
        with pytest.raises(APIError):
            await api.call("/board/dismiss", {}, {"id": item["id"]}, {}, "POST")
    assert await board(api) == items
    svc.problems.clear()
    await svc.notifications.update({})
    api.unsaved.clear()
    svc.board.config_result(CID, "fake-tool", "applied")
    config["plugins"]["fake-tool"]["approved_permissions"] = permissions
    write_yaml(path, config)
    resolved = await board(api)
    assert {item["kind"] for item in resolved} == kinds
    assert all(item["level"] == "info" and item["action"] is None for item in resolved)
    assert await board(api) == resolved


async def test_board_sent_notifications_trip_dismiss_restart_and_expiry(tmp_path):
    clock = MockClock()
    api = management(tmp_path, clock)
    n = api.svc.notifications
    n.plugins = [(FakeNotifier(clock), False)]
    await n.update(
        {
            f"platform_offline:{CID}:fake-channel": "fictional-secret",
            f"startup_stalled:{CID}": "fictional-secret",
            "backup_key:instance": "fictional-secret",
        }
    )
    await n.safety_trip(CID, "fictional-secret", 3, (clock.now() + timedelta(hours=1)).isoformat())
    items = await board(api)
    assert {item["kind"] for item in items} == {"platform_offline", "safety_belt"}
    assert "fictional-secret" not in (tmp_path / "supervisor/board.json").read_text("utf-8")
    assert "fictional-secret" not in json.dumps(items)
    result = await api.call("/board/dismiss", {}, {"id": items[0]["id"]}, {}, "POST")
    validate("board-dismiss", result)
    assert result == {"dismissed": True}
    restarted = management(tmp_path, clock)
    clock.advance(86_400 - 1)
    assert await board(restarted) == items[1:]
    clock.advance(1)
    assert await board(restarted) == []
    assert await board(management(tmp_path, clock)) == []


async def test_model_outage_board_threshold_duration_and_recovery(tmp_path):
    clock = MockClock()
    api = management(tmp_path, clock)
    row = api.svc.rows[CID]
    row.update(state="running", model_outage={"started_at": clock.now().isoformat(), "pending": 1})
    clock.advance(600)
    assert await board(api) == []
    clock.advance(1)
    (item,) = await board(api)
    assert item["kind"] == "model_outage" and item["level"] == "act"
    assert (
        item["text"]
        == "她连不上模型服务已 10 分钟，请检查这台机器的网络；恢复后她会补回没回上的消息"
    )
    assert item["action"] == {"type": "cli", "command": "clytie status"}
    clock.advance(60)
    (longer,) = await board(api)
    assert longer["id"] == item["id"] and "已 11 分钟" in longer["text"]
    row.pop("model_outage")
    (ended,) = await board(api)
    assert ended["kind"] == "model_outage" and ended["level"] == "info"
    assert ended["action"] is None and "已解决" in ended["text"]
    assert await board(management(tmp_path, clock)) == [ended]


async def test_board_caps_persisted_info_at_fifty(tmp_path):
    api = management(tmp_path, MockClock())
    n = api.svc.notifications
    n.plugins = [(FakeNotifier(api.clock), False)]
    for index in range(51):
        await n.update({f"platform_offline:{CID}:fake-channel-{index}": "fictional-secret"})
        api.clock.advance(1)
    assert len(read(tmp_path / "supervisor/board.json")) == 50
    items = await board(management(tmp_path, api.clock))
    assert len(items) == 50
    assert "fake-channel-50" in items[0]["text"]
    assert "fake-channel-1" in items[-1]["text"]


async def test_stopped_overview_and_status_are_file_only(tmp_path):
    home, _, instance, config = make_home(tmp_path)
    clock = MockClock()
    api = management(home, clock)
    result = await api.call(OVERVIEW, {"cid": CID}, {}, {}, "GET")
    validate("overview", result)
    assert result == {
        "persona": True,
        "appearance": False,
        "model": {"plugin": "fake-model", "name": None},
    }
    since = clock.now().isoformat()
    write(home / "backups/regular" / INDEX, {"records": {"fake": {"completed_at": since}}})
    row = api.svc.rows[CID]
    row.update(state="running", channels={"fake-channel": "online"})
    api.svc._observe_channels(CID, SampleTime(clock.monotonic(), clock.now()), None)
    clock.advance(5)
    api.svc._observe_channels(CID, SampleTime(clock.monotonic(), clock.now()), None)
    status = await api.call("/status", {}, {}, {}, "GET")
    validate("status", status)
    assert status["timezone"] == instance["timezone"]
    assert status["now"] == clock.now().isoformat() and status["uptime"] == 5
    assert status["last_backup_at"] == since
    assert status["companions"][CID]["name"] == config["names"]["internal"]
    assert status["companions"][CID]["channel_online_since"] == {"fake-channel": since}
    row["channels"]["fake-channel"] = "offline"
    api.svc._observe_channels(CID, SampleTime(clock.monotonic(), clock.now()), None)
    assert row["channel_online_since"] == {}


async def test_live_overview_uses_daily_ledger_counts_and_projects_categories(tmp_path):
    agent, _, _ = await make_agent(
        tmp_path,
        {"finish": "stop", "text": "fictional-secret"},
        ECHO,
        {"finish": "stop", "text": "fictional-secret"},
        changes={"proactive": {"tools": {"echo": {"daily": 3}}}},
    )
    try:
        agent.clock.local_tz = ZoneInfo("Asia/Shanghai")
        await agent.receive(event(agent, text="fictional-secret"))
        await agent.drain()
        reply_time = agent.clock.now().isoformat()
        agent.clock.advance(3)
        await agent.submit("owner_private", topic="fictional-secret", reason="contract", tools=True)
        await agent.drain()
        runtime = SimpleNamespace(
            home=tmp_path, clock=agent.clock, cid=CID, host=agent.host, agent=agent
        )
        result = await companion_operation(runtime, "overview", {})
        assert result["usage"][0]["used"] == agent.ledger.proactive_counts()["echo"] == 1
        assert result["usage"][0]["limit"] == 3
        task = result["recent_tasks"][0]
        assert task["scene"] == "proactive" and task["requester"] == "self"
        assert task["status"] == "ok" and result["last_reply_at"] == reply_time
        assert not result["today_events"]
        assert all(v not in json.dumps(result) for v in ("owner_private", "fictional-secret"))
        agent.clock.advance(16 * 3600)
        tomorrow = await companion_operation(runtime, "overview", {})
        assert tomorrow["usage"][0]["used"] == 0
        assert tomorrow["recent_tasks"] == [task]
        agent.clock.advance(86_400)
        assert not (await companion_operation(runtime, "overview", {}))["recent_tasks"]
    finally:
        await finish(agent)


async def test_overview_reads_through_running_storage_owner(tmp_path):
    async with ready_runtime(tmp_path) as runtime:
        activity = await companion_operation(runtime, "overview", {})
        assert set(activity) == {"last_reply_at", "usage", "recent_tasks", "today_events"}


async def test_overview_counts_all_heavy_completions_but_only_eight_recent_tasks(tmp_path):
    home, _, _, _ = make_home(tmp_path)
    agent, _, _ = await make_agent(tmp_path)
    try:
        clock = agent.clock
        api = management(home, clock)
        api.svc.rows[CID]["state"] = "running"
        runtime = SimpleNamespace(home=home, clock=clock, cid=CID, host=agent.host, agent=agent)

        async def request(cid, op, args, **kwargs):
            assert cid == CID
            return await companion_operation(runtime, op, args)

        api.svc.request = request
        agent.declarations = lambda: {
            "paint": ("fake-tool", {"heavy": True, "ability": {"name": "画画"}})
        }
        ledger = agent.ledger
        with ledger.transaction():
            for index in range(10):
                clock.advance(10)
                row = dict(
                    task_id=f"{index:08x}",
                    tool="paint",
                    kind="task",
                    claimed_at=ledger.now(),
                    requester={"role": "member", "display_name": "fictional-secret"},
                    conversation_id="test_group",
                    feed=index == 8,
                    exec_status="ok",
                    source_event_id=f"fictional-secret-{index}",
                )
                if index == 7:
                    row["conversation_id"] = "fictional-secret-unregistered"
                    ledger.put(
                        "inbound", row["source_event_id"], {"conversation": {"kind": "group"}}
                    )
                clock.advance(3)
                ledger.put("record", str(index), dict(row, finished_at=ledger.now()))
            for index, (state, target) in enumerate(
                [("sent", None), ("sent", "fictional-secret"), ("failed", None), ("unknown", None)]
            ):
                ledger.put(
                    "intent",
                    str(index),
                    dict(
                        kind="feed",
                        status=state,
                        feed_at=ledger.now(),
                        delete_target=target,
                        parts=["fictional-secret"],
                    ),
                )
        data = await api.call(OVERVIEW, {"cid": CID}, {}, {}, "GET")
        validate("overview", data)
        tasks = data["recent_tasks"]
        assert [row["id"] for row in tasks] == [f"{i:08x}" for i in range(9, 1, -1)]
        assert (tasks[0]["scene"], tasks[0]["requester"]) == ("group", "member")
        assert (tasks[1]["scene"], tasks[1]["requester"]) == ("feed", "self")
        assert tasks[2]["scene"] == "group"
        assert tasks[0]["duration_seconds"] == 3 and tasks[0]["label"] == "画画"
        assert [e["kind"] for e in data["today_events"]].count("task") == 10
        assert [e["kind"] for e in data["today_events"]].count("feed") == 1
        assert all(value not in json.dumps(data) for value in ("test_group", "fictional-secret"))
    finally:
        await finish(agent)
