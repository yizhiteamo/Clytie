"""B20 使用 U1 配置服务与临时伴侣。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.api.server import match
from clytie.config import load_home, thaw
from clytie.supervisor.board import Board

from .host_helpers import enable, host
from .test_api_plugin_config import CID, PID, PLAN, apply, call, plan
from .test_api_plugin_config import api as settings_api  # noqa: F401
from .test_webui_overview import validate

MARK = {"adjustable": True}
WHY = "虚构的调整理由"
RULE = {"min": 1, "max": 9}


@pytest.fixture
def settings(settings_api):  # noqa: F811
    api = settings_api
    manifest = api.home / "plugins" / PID / "plugin.json"
    data = json.loads(manifest.read_bytes())
    fields = data["config"]["properties"]
    fields["nested"]["title"] = "时段"
    for key in ("limit", "flag", "nested"):
        fields[key]["x-companion"] = MARK
    fields["limit"]["x-ui"] = {"label": "次数"}
    fixed = dict(
        type="array",
        items=dict(type="number", minimum=1, maximum=8),
        minItems=2,
        maxItems=2,
        default=[2, 3],
    )
    fields["nested"]["properties"]["hours"] = fixed
    fields["plain"] = fixed
    fields["variable"] = {**fixed, "maxItems": 3}
    fields["choice"] = {
        "type": "string",
        "enum": ["low", "high"],
        "default": "low",
        "x-companion": MARK,
    }
    manifest.write_text(json.dumps(data), encoding="utf8")
    api.path = api.home / "companions" / CID / "companion.yaml"
    api.svc.board = Board(api.home, api.clock, None)
    return api


async def allow(api, rules, changes=None):
    preview = await call(api, PLAN, {"self_config": rules, "changes": changes or {}})
    return await apply(api, preview)


async def summary(api):
    route, params = match("GET", f"/api/v1/companions/{CID}/self-config")
    result = await api.call(route, params, {}, {}, "GET")
    validate("self_config", result)
    return result


async def test_marked_fixed_array_is_edited_whole(settings):
    view = await call(settings)
    pointer = "/nested/hours"
    assert view["fields"][pointer]["editable"]
    assert view["adjustable"][pointer]["range"] == {"min": 1, "max": 8}
    for path in ("/plain", "/variable", "/objects", "/nested/hours/0"):
        with pytest.raises(APIError, match="config_not_editable") as caught:
            await plan(settings, {path: [1, 2]})
        assert caught.value.result["reason"] == "complex_field"
    for value in ([2], [2, 9], [True, 3]):
        with pytest.raises(APIError, match="config_invalid") as caught:
            await plan(settings, {pointer: value})
        assert pointer in caught.value.result["errors"][0]["pointer"]
    await allow(settings, {pointer: {"max": 6}}, {pointer: [1.5, 4]})
    view = await call(settings)
    assert view["effective"]["nested"]["hours"] == [1.5, 4]
    assert view["adjustable"][pointer]["allow"] == {"max": 6}
    assert "value" not in (await summary(settings))["items"][0]


@pytest.mark.parametrize(
    "path,rule",
    [
        ("/limit", {"min": -1}),
        ("/limit", {"min": 3, "max": 1}),
        ("/choice", {"values": ["other"]}),
        ("/text", {}),
        ("/nested", {}),
        ("/credential", {}),
        ("/unknown", {}),
        ("/flag", {"min": 1}),
    ],
)
async def test_invalid_allow_plan_reports_path(settings, path, rule):
    before = settings.path.read_bytes()
    with pytest.raises(APIError, match="config_(not_editable|invalid)") as caught:
        await allow(settings, {path: rule})
    assert path in str(caught.value.result)
    assert before == settings.path.read_bytes()
    assert not (settings.path.parent / "config-history").exists()


async def test_range_only_refresh_preserves_comments_and_runtime(settings):
    api = settings
    api.path.write_bytes(
        api.path.read_bytes() + b"\nself_config:\n  cooldown_days: 2 # keep days\n  allow: {}\n"
    )
    report = load_home(api.home)
    assert report.valid, report.errors
    h = host(api.home, clock=api.clock)
    h.configure_report(report)
    agent = SimpleNamespace(config=thaw(report.plugin_configs[CID]["config"]))
    runtime = SimpleNamespace(home=api.home, clock=api.clock, cid=CID, host=h, agent=agent)

    async def request(cid, op, args, **kwargs):
        return await companion_operation(runtime, op, args)

    api.svc.request = request
    api.svc.rows[CID]["state"] = "running"
    try:
        old = await enable(h, PID)
        rule = {**RULE, "ask_first": True}
        assert await allow(api, {"/limit": rule}) == {"result": "applied"}
        assert agent.config["self_config"]["allow"][PID]["/limit"] == rule
        view = await call(api)
        assert view["limits"]["cooldown_days"] == 2
        assert view["adjustable"]["/limit"]["allow"] == rule
        assert view["history"][0]["changes"][0]["path"] == f"self_config.allow.{PID}./limit"
        assert view["history"][0]["actor"] == "webui"
        (item,) = (await summary(api))["items"]
        assert item["ask_first"] and item["value"] == 3
        await allow(api, {"/limit": None})
        assert not agent.config["self_config"]["allow"].get(PID)
        assert not (await summary(api))["items"]
        assert h.runtimes[CID, PID] is old
        assert old.plugin.calls == [("start", 3, None)]
        source = api.path.read_text(encoding="utf8")
        assert "limit: 3 # keep this" in source and "2 # keep days" in source
        assert source.index("cooldown_days:") < source.index("allow:")
        assert set(yaml.safe_load(source)["self_config"]) == {"cooldown_days", "allow"}
    finally:
        await h.close()


@pytest.fixture(scope="module")
def prepare_allowlist():
    # Run the same WebUI grant once per worker. Keep only immutable, relative file
    # contents so every case still gets a fresh home, clock, management API and host.
    template = ()

    async def prepare(api):
        nonlocal template
        if template:
            for relative, content in template:
                target = api.home / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            return

        rules = {
            "/limit": RULE,
            "/flag": {},
            "/choice": {"ask_first": True},
            "/nested/a~1b": {},
            "/nested/hours": {"max": 5},
        }
        assert await allow(api, rules) == {"result": "saved"}
        history = api.path.parent / "config-history"
        files = (api.path, api.svc.audit.path, *history.iterdir())
        template = tuple((path.relative_to(api.home), path.read_bytes()) for path in files)

    return prepare


@pytest.fixture
async def live(settings, prepare_allowlist):
    api = settings
    await prepare_allowlist(api)
    h = host(api.home, clock=api.clock)
    report = load_home(api.home)
    assert report.valid, report.errors
    h.configure_report(report)
    runtime = SimpleNamespace(
        home=api.home,
        clock=api.clock,
        cid=CID,
        host=h,
        agent=SimpleNamespace(config=thaw(report.plugin_configs[CID]["config"])),
    )

    async def request(cid, op, args, **kwargs):
        return await companion_operation(runtime, op, args)

    api.svc.request = request
    api.svc.rows[CID]["state"] = "running"
    api.runtime = runtime
    try:
        await enable(h, PID)
        yield api
    finally:
        await h.close()


def change(value, path="/limit", *, asked=False):
    return dict(
        action="change", plugin=PID, path=path, value=value, asked_by_owner=asked, reason=WHY
    )


async def adjust(api, args=None, *, owner=True, private=True):
    return await api.adjust_setting(CID, args or {"action": "list"}, owner=owner, private=private)


def snapshot(api):
    directory = api.path.parent / "config-history"
    return api.path.read_bytes(), {p.name: p.read_bytes() for p in directory.iterdir()}


async def rejected(api, code, args, **kwargs):
    before = snapshot(api)
    result = await adjust(api, args, **kwargs)
    assert result["error"] == code
    assert snapshot(api) == before
    return result


def item(state, path="/limit"):
    return next(i for i in state["items"] if i["path"] == path)


async def test_companion_success_projection_board_history_backup(live, tmp_path):
    from clytie.backup.deployment_capture import capture_deployment

    from .host_helpers import ROOT

    assert await adjust(live, change(5)) == dict(before=3, after=5, result="applied")
    assert live.runtime.host.runtimes[CID, PID].plugin.limit == 5
    state = await adjust(live)
    assert len(state["items"]) == 5 and state["remaining"] == 0
    assert item(state)["value"] == 5 and item(state)["range"] == RULE
    assert item(state)["reason"] == "cooldown" and not item(state)["can_adjust"]
    assert item(state, "/choice")["reason"] == "ask_first"
    assert "fictional-reference" not in str(state) and "fake-secret" not in str(state)
    assert WHY not in str(state) and "/text" not in str(state)
    row = (await call(live))["history"][0]
    assert row["actor"] == row["requested_by"] == "companion" and row["reason"] == WHY
    assert (await call(live))["adjustable"]["/limit"]["last_change"]["reason"] == WHY
    (info,) = live.svc.board.items()
    validate("board", {"items": [info]})
    assert info["level"] == "info" and all(
        x in info["text"] for x in ("次数", "3", "5", "她自己的想法")
    )
    assert WHY not in live.svc.board.path.read_text(encoding="utf8")
    assert WHY not in live.svc.audit.path.read_text(encoding="utf8")
    assert WHY not in str(live.runtime.host.log.entries)
    work = tmp_path / "snapshot"
    capture_deployment(live.home, work, [CID], ROOT, lambda: None)
    relative = f"companions/{CID}/config-history/changes.jsonl"
    assert (work / relative).read_bytes() == (live.home / relative).read_bytes()
    live.clock.advance(24 * 3600)
    assert not live.svc.board.items()


async def test_nested_name_in_list_summary_recent_and_board(live):
    path = "/nested/a~1b"
    assert (await call(live))["adjustable"][path]["label"] == "a/b"
    assert (await adjust(live, change(6, path)))["result"] == "applied"
    overview = await summary(live)
    assert item(overview, path)["plugin_name"] == "示例插件"
    for state in (overview, await adjust(live)):
        assert item(state, path)["label"] == state["recent"][0]["label"] == "时段 · a/b"
        assert item(state)["label"] == "次数"
    (notice,) = live.svc.board.items()
    assert "时段 · a/b" in notice["text"]


async def test_denials_and_no_changes(live, monkeypatch):
    await rejected(live, "not_owner", change(5, asked=True), owner=False)
    await rejected(live, "own_idea_only_in_private", change(5), private=False)
    await rejected(live, "not_allowed", change("fictional", "/text"))
    await rejected(live, "out_of_range", change(0))
    await rejected(live, "out_of_range", change([2, 6], "/nested/hours"))
    await rejected(live, "unchanged", change(3))
    await rejected(live, "ask_first", change("high", "/choice"))
    await rejected(live, "config_invalid", change(True, "/flag"))
    await rejected(live, "config_invalid", {**change(4), "reason": "a" * 101})

    async def stale(*args, **kwargs):
        raise APIError("plan_stale", 409)

    monkeypatch.setattr(live.plugin_config, "apply", stale)
    await rejected(live, "busy", change(4))
    live.svc.rows[CID]["state"] = "stopped"
    await rejected(live, "unavailable", change(4))


@pytest.mark.parametrize(
    "path,value",
    [("/replies/network_wait_private", "虚构设置"), ("/model_outage/re_reply", False)],
)
async def test_tool_cannot_change_core_outage_settings(live, tmp_path, path, value):
    from functools import partial

    from .test_agent import event, finish, make_agent
    from .test_agent_self_config import NAME, tool_result
    from .test_memory_agent import tool

    agent, _, model = await make_agent(tmp_path / "dialogue")
    try:
        agent.config["self_config"] = live.runtime.agent.config["self_config"]
        agent.adjust_setting = partial(live.adjust_setting, CID)
        before = snapshot(live)
        for pid in ("core", PID):
            args = {**change(value, path, asked=True), "plugin": pid}
            model.turns.append(tool(NAME, **args))
            await agent.receive(event(agent))
            await agent.drain()
            assert NAME in model.requests[-2].callable_tools
            assert tool_result(model.requests[-1]) == "not_allowed"
        assert snapshot(live) == before
    finally:
        await finish(agent)


async def test_calendar_rules_and_overlap(live):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(load_home(live.home).instance["timezone"])
    live.clock.set(datetime(2001, 1, 1, 23, 59, tzinfo=zone).astimezone(timezone.utc))
    assert (await adjust(live, change(4)))["result"] == "applied"
    result = await rejected(live, "daily_limit", change(5, "/nested/a~1b"))
    assert result["until"] == "2001-01-02"
    assert (await adjust(live, change(5, asked=True), private=False))["result"] == "applied"
    state = await adjust(live)
    assert state["recent"][0]["requested_by"] == "owner"
    assert "你让她改的" in live.svc.board.items()[0]["text"]
    denial = await rejected(live, "owner_recent", change(6))
    assert item(state)["reason"] == denial["error"]
    assert item(state)["until"] == denial["until"] == "2001-01-08"
    assert (await adjust(live, change("high", "/choice", asked=True)))["result"] == "applied"
    refusal = await rejected(live, "ask_first", change("low", "/choice"))
    assert not refusal.get("until") and not item(await adjust(live), "/choice").get("until")
    live.clock.advance(60)
    assert (await adjust(live))["remaining"] == 1
    assert (await adjust(live, change(5, "/nested/a~1b")))["result"] == "applied"
    await rejected(live, "cooldown", change(6, "/nested/a~1b"))
    live.clock.advance(6 * 24 * 3600)
    assert (await adjust(live, change(6)))["result"] == "applied"


async def test_revert_checks_current_range_and_counts(live):
    await adjust(live, change(5))
    number = (await adjust(live))["recent"][0]["number"]
    revert = dict(action="revert", number=number, asked_by_owner=True, reason=WHY)
    await allow(live, {"/limit": {"min": 4}})
    await rejected(live, "out_of_range", revert)
    await allow(live, {"/limit": {}})
    assert await adjust(live, revert) == dict(before=5, after=3, result="applied")
    assert len((await adjust(live))["recent"]) == 2
    await rejected(live, "owner_recent", change(7))
    live.clock.advance(7 * 24 * 3600)
    revert.update(number=(await adjust(live))["recent"][0]["number"], asked_by_owner=False)
    assert (await adjust(live, revert))["after"] == 5
    assert (await adjust(live))["remaining"] == 0
    await rejected(live, "cooldown", change(6))


async def test_owner_lock_zero_limits_and_five_recent(live):
    await apply(live, await plan(live, {"/limit": 4}))
    await rejected(live, "owner_recent", change(5))
    config = yaml.safe_load(live.path.read_bytes())
    config["self_config"].update(
        own_idea_per_day=3, owner_asked_per_day=3, cooldown_days=0, owner_lock_days=0
    )
    from .test_config import write_yaml

    write_yaml(live.path, config)
    for asked in (False, True):
        for value in (5, 6, 7):
            assert (await adjust(live, change(value, asked=asked)))["result"] == "applied"
        await rejected(live, "daily_limit", change(8, asked=asked))
    assert len((await adjust(live))["recent"]) == 5
    assert len((await summary(live))["recent"]) == 5


@pytest.mark.parametrize(
    "hot,value,result,note",
    [(False, 5, "restart_required", "重启伴侣后生效"), (True, 9, "saved_not_applied", "没能生效")],
)
async def test_file_value_and_pending_status(live, hot, value, result, note):
    path = live.home / "plugins" / PID / "plugin.json"
    manifest = json.loads(path.read_bytes())
    manifest["hot_reload"] = hot
    path.write_text(json.dumps(manifest), encoding="utf8")
    assert (await adjust(live, change(value)))["result"] == result
    for state in (await summary(live), await adjust(live)):
        assert item(state)["value"] == value
        assert note in item(state)["status_note"] and "仍按 3 运行" in item(state)["status_note"]
    await rejected(live, "unchanged", change(value))
    if hot:
        assert any(i["level"] == "act" for i in live.svc.board.items())
    old = live.runtime.host.runtimes[CID, PID]
    assert old.ctx.config["limit"] == 3
    live.svc.rows[CID]["state"] = "stopped"
    stopped = item(await summary(live))
    assert "value" not in stopped and stopped["status_note"] == "已保存"
    if not hot:
        await live.runtime.host.close()
        restarted = host(live.home, clock=live.clock)
        restarted.configure_report(load_home(live.home))
        live.runtime.host = restarted
        live.svc.rows[CID]["state"] = "running"
        try:
            await enable(restarted, PID)
            assert "status_note" not in item(await summary(live))
            assert "status_note" not in item(await adjust(live))
        finally:
            await restarted.close()


async def test_rollback_leaves_no_new_backup(live):
    live.writer.validate = lambda: False
    await rejected(live, "config_invalid", change(7))


async def test_concurrent_requests_share_webui_lock(live):
    async with live.serial:
        first = asyncio.create_task(adjust(live, change(5)))
        second = asyncio.create_task(adjust(live, change(6, "/nested/a~1b")))
        await live.clock.sleep(0)
        assert not first.done() and not second.done()
    results = await asyncio.gather(first, second)
    assert results[0]["result"] == "applied"
    assert results[1]["error"] == "daily_limit"
    assert len((await adjust(live))["recent"]) == 1


async def test_wait_stop_bounds_setting_lock_without_file_access(live, monkeypatch):
    from .test_supervisor import spin

    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_stop(cid, mode):
        assert (cid, mode) == (CID, "wait")
        entered.set()
        await release.wait()

    def forbidden(*args, **kwargs):
        pytest.fail("lock timeout touched persistent state")

    live.svc.stop_companion = wait_stop
    route, params = match("POST", f"/api/v1/companions/{CID}/stop")
    stop = asyncio.create_task(live.call(route, params, {"task_mode": "wait"}, {}, "POST"))
    await entered.wait()
    args = change(5)
    before = snapshot(live)
    request = asyncio.create_task(adjust(live, args))
    try:
        with monkeypatch.context() as guard:
            guard.setattr("clytie.api.management.file_lock", forbidden)
            guard.setattr("clytie.api.self_config.Settings", forbidden)
            guard.setattr(live.svc.audit, "append", forbidden)
            await spin()
            live.clock.advance(9)
            await spin()
            assert not request.done()
            live.clock.advance(1)
            await spin()
            assert request.done() and request.result() == {"error": "busy"}
            assert live.serial.locked() and not stop.done()
            assert snapshot(live) == before
    finally:
        release.set()
        await stop
        await request
    assert (await adjust(live, args))["result"] == "applied"


@pytest.mark.parametrize("stopping", ["stopped", "stopping", "phase", "supervisor"])
async def test_setting_rechecks_shutdown_after_lock(live, stopping):
    before = snapshot(live)
    async with live.serial:
        request = asyncio.create_task(adjust(live, change(5)))
        await live.clock.sleep(0)
        assert not request.done()
        if stopping == "supervisor":
            live.svc.stopping = True
        elif stopping == "phase":
            live.svc.rows[CID]["phase"] = "stopping"
        else:
            live.svc.rows[CID]["state"] = stopping
    assert await request == {"error": "unavailable"}
    assert snapshot(live) == before


async def test_tool_loop_serves_reload_while_awaiting_daemon(live, tmp_path):
    # 真实工具循环挂起时，监控循环必须还能接收反向热加载的回执。
    from clytie.api.management import Management
    from clytie.supervisor.service import Supervisor
    from clytie.supervisor.settings_channel import SettingsChannel

    from .test_agent import event, finish, make_agent
    from .test_memory_agent import tool
    from .test_supervisor import FakeLauncher, spin

    launcher = FakeLauncher()
    svc = Supervisor(live.home, [CID], launcher, live.clock)
    api = Management(svc, None)
    await svc.start()
    await spin()
    child = svc.children[CID]
    await child.ready()
    await svc.ready_events[CID].wait()
    agent, _, model = await make_agent(tmp_path / "dialogue")
    agent.config["plugins"][PID] = {"config": {"limit": 3}}
    live.runtime.agent = agent
    channel = SettingsChannel(
        lambda kind, **fields: child.queue.put_nowait(dict(type=kind, **fields))
    )
    agent.adjust_setting = channel.request
    send = child.send

    async def dispatch(frame):
        if frame["type"] == "settings_reply":
            channel.receive(frame)
        elif frame["type"] == "request":
            result = await companion_operation(live.runtime, frame["op"], frame["args"])
            await child.queue.put(dict(type="response", id=frame["id"], ok=True, result=result))
        else:
            await send(frame)

    child.send = dispatch
    try:
        old = live.runtime.host.runtimes[CID, PID]
        await allow(api, {"/limit": {"min": 2}})
        assert live.runtime.host.runtimes[CID, PID] is old
        model.turns.append(tool("core_adjust_setting", **change(5)))
        await agent.receive(event(agent))
        await agent.drain()
        assert "你可以调整的习惯" in str(model.requests[0].messages)
        assert "core_adjust_setting" in model.requests[0].callable_tools
        assert live.runtime.host.runtimes[CID, PID].plugin.limit == 5
        assert agent.config["plugins"][PID]["config"]["limit"] == 5
        assert not channel.pending and not svc.requests and not api.serial.locked()
        assert WHY not in str(agent.log.entries)
        await allow(api, {path: None for path in agent.config["self_config"]["allow"][PID]})
        await agent.receive(event(agent))
        await agent.drain()
        assert "你可以调整的习惯" not in str(model.requests[-1].messages)
        assert "core_adjust_setting" not in model.requests[-1].callable_tools
    finally:
        await finish(agent)
        await svc.stop("cancel")
