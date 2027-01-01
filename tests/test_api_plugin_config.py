"""U1a 配置读取、计划、写回和运行中切换。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.config import load_home
from clytie.supervisor.board import Board
from clytie.supervisor.common import Audit

from .host_helpers import ROOT, enable, host, plugin
from .test_api_management import management
from .test_config import make_home, write_yaml

CID, PID = "companion_a", "test-settings"
GET = "/companions/<cid>/config/plugins/<pid>"
PLAN = GET + "/plan"
APPLY = "/companions/<cid>/config/apply"
CREDENTIAL_MARKER = "x-clytie-secret"
NUMBER = {"type": "integer", "minimum": 0, "maximum": 9, "default": 1}
VIDEO = {"status": "unavailable", "reason": "ffmpeg_unavailable"}
STATEFUL = """
from clytie.sdk import PluginUnavailable


class Plugin:
    live = 0
    peak = 0
    calls = []
    fail_recovery = False

    async def start(self, ctx):
        self.ctx = ctx
        self.limit = ctx.config["limit"]
        cls = type(self)
        cls.live += 1
        cls.peak = max(cls.peak, cls.live)
        previous = await ctx.storage.get("schedule")
        cls.calls.append(("start", self.limit, previous))
        self.schedule = {"limit": self.limit, "completed": (previous or {}).get("completed", 0)}
        await ctx.storage.set("schedule", self.schedule)
        if self.limit == 9 or cls.fail_recovery:
            self.schedule["completed"] = -1
            await ctx.state.set({"status": "failed_trial"})
            raise PluginUnavailable("trial_failed" if self.limit == 9 else "recovery_failed")

    async def stop(self):
        cls = type(self)
        cls.calls.append(("stop", self.limit))
        await self.ctx.storage.set("schedule", self.schedule)
        cls.live -= 1
"""


@pytest.fixture
def api(tmp_path):
    home, _, instance, companion = make_home(tmp_path)
    instance["plugins"] = {PID: {"config": {"limit": 2}}}
    write_yaml(home / "clytie.local.yaml", instance)
    path = home / "companions" / CID / "companion.yaml"
    companion["plugins"][PID] = {
        "enabled": True,
        "config": {
            "limit": 3,
            "credential": "fictional-reference",
            "private_value": "fake-secret",
            "targets": {"private_room": "fictional-room"},
            "nested": {"a/b": 4},
        },
    }
    write_yaml(path, companion)
    path.write_bytes(path.read_bytes().replace(b"limit: 3", b"limit: 3 # keep this"))
    plugin(
        home,
        PID,
        source=STATEFUL,
        hot_reload=True,
        config={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": NUMBER,
                "unbounded": {"type": "integer", "minimum": 1},
                "flag": {"type": "boolean", "default": False},
                "text": {"type": "string"},
                "credential": {"type": "string", "x-ui": {"readonly": True}},
                "private_value": {"type": "string", CREDENTIAL_MARKER: True},
                "targets": {"type": "object", "x-ui": {"hidden": True}},
                "nested": {"type": "object", "properties": {"a/b": NUMBER, "extra": NUMBER}},
                "objects": {"type": "array", "items": {"type": "object"}},
            },
            "if": {"required": ["flag"], "properties": {"flag": {"const": True}}},
            "then": {"properties": {"limit": {"minimum": 4}}},
        },
    )
    report = load_home(home)
    assert report.valid, report.errors
    result = management(home)
    result.svc.audit = Audit(home, result.clock)
    return result


async def call(api, route=GET, data=None, pid=PID, actor="webui"):
    params = {"cid": CID, "actor": actor}
    if route != APPLY:
        params["pid"] = pid
    response = await api.call(route, params, data or {}, {}, "GET" if route == GET else "POST")
    kind = {GET: "plugin_config", PLAN: "plugin_config_plan", APPLY: "plugin_config_apply"}[route]
    schema = json.loads((ROOT / f"schemas/api/{kind}.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(response)
    return response


async def plan(api, changes=None, reset=None, **kwargs):
    return await call(api, PLAN, {"changes": changes or {}, "reset": reset or []}, **kwargs)


async def apply(api, preview, **kwargs):
    return await call(api, APPLY, {"plan_id": preview["plan_id"]}, **kwargs)


async def test_bound_configs_keep_channel_order_without_account_ids(api):
    pid = "fictional-platform"
    plugin(
        api.home,
        pid,
        category="channel",
        contributes={"channel": {"factory": "make_channel", "platform": "fictional"}},
        config={"type": "object", "properties": {"limit": NUMBER, "other": NUMBER}},
    )
    path = api.home / "companions" / CID / "companion.yaml"
    instance_path = api.home / "clytie.local.yaml"
    instance, config = yaml.safe_load(instance_path.read_bytes()), yaml.safe_load(path.read_bytes())
    config["plugins"][pid] = {"enabled": True, "config": {"other": 4}}
    for suffix, limit in (("b", 7), ("a", 2)):
        ref = "logical_" + suffix
        instance["accounts"][ref] = {"channel": pid, "account": "private_" + suffix}
        config["channels"].append({"plugin": pid, "account": ref, "config": {"limit": limit}})
    write_yaml(instance_path, instance)
    write_yaml(path, config)
    report = load_home(api.home)
    assert report.valid, report.errors
    view = await call(api, pid=pid)
    assert not view["editable"] and view["reason"] == "bound_config"
    assert view["bindings"] == [
        dict(
            index=i,
            role="channel",
            effective={"limit": n, "other": 4},
            sources={"/limit": "bound", "/other": "companion"},
        )
        for i, n in enumerate((7, 2), start=1)
    ]
    assert not any(x in json.dumps(view) for x in ("logical_", "private_", "example_bot"))


async def test_config_layers_and_reasons_without_sensitive_values(api):
    view = await call(api)
    assert [view["layers"][k]["limit"] for k in ("default", "instance", "companion")] == [1, 2, 3]
    assert view["effective"]["limit"] == 3
    assert view["fields"]["/limit"]["source"] == "companion"
    assert view["fields"]["/flag"]["source"] == "default"
    assert view["fields"]["/credential"]["reason"] == "readonly"
    assert view["fields"]["/objects"]["reason"] == "complex_field"
    assert view["fields"]["/unbounded"]["reason"] == "complex_field"
    assert "fictional-" not in json.dumps(view)
    assert "fake-secret" not in json.dumps(view)
    model = await call(api, pid="fake-model")
    assert model["reason"] == "bound_config"
    assert [b["role"] for b in model["bindings"]] == ["model"]
    assert (await call(api, pid="echo-tool"))["reason"] == "not_enabled"
    for path in ("/credential", "/targets", "/private_value", "/objects", "/nested", "/unknown"):
        with pytest.raises(APIError, match="config_not_editable"):
            await plan(api, {path: "fictional"})


@pytest.mark.parametrize("path,value", [("/limit", 10), ("/limit", "3"), ("/flag", True)])
async def test_invalid_change_has_field_and_no_values(api, path, value):
    with pytest.raises(APIError, match="config_invalid") as caught:
        await plan(api, {path: value})
    assert caught.value.status == 400
    assert caught.value.result["errors"][0]["pointer"] == f"/plugins/{PID}/config/limit"
    assert set(caught.value.result["errors"][0]) == {"pointer", "code", "file"}


async def test_config_plan_comments_backup_reset_history_and_audit(api):
    path = api.home / "companions" / CID / "companion.yaml"
    original = path.read_bytes()
    preview = await plan(api, {"/limit": 5})
    assert preview["effect"] == "stopped"
    assert preview["changes"] == [
        {
            "path": "/limit",
            "before": 3,
            "after": 5,
            "before_source": "companion",
            "after_source": "companion",
        }
    ]
    assert path.read_bytes() == original
    assert await apply(api, preview) == {"result": "saved"}
    history = path.parent / "config-history"
    assert next(history.glob("companion.yaml.*")).read_bytes() == original
    assert path.read_bytes() == original.replace(b"limit: 3", b"limit: 5")
    reset = await plan(
        api,
        {"/text": "fictional-edit", "/nested/extra": 8},
        ["/limit", "/nested/a~1b"],
        actor="cli",
    )
    await apply(api, reset, actor="cli")
    local = yaml.safe_load(path.read_bytes())["plugins"][PID]["config"]
    assert "limit" not in local and local["nested"] == {"extra": 8}
    view = await call(api)
    assert view["effective"]["limit"] == 2 and view["fields"]["/limit"]["source"] == "instance"
    assert view["history"][0]["actor"] == "cli"
    assert view["history"][1]["actor"] == "webui"
    assert view["history"][1]["changes"] == preview["changes"]
    audit = api.svc.audit.path.read_text(encoding="utf8")
    assert "/text" in audit and PID in audit and "fictional-edit" not in audit
    log = history / "changes.jsonl"
    log.write_bytes(log.read_bytes() * 100)
    await apply(api, await plan(api, {"/limit": 3}))
    assert len(log.read_bytes().splitlines()) == 200
    assert len((await call(api))["history"]) == 5


async def test_stale_expired_and_validation_rollback(api):
    path = api.home / "companions" / CID / "companion.yaml"
    preview = await plan(api, {"/limit": 6})
    original = path.read_bytes() + b"\n# edited\n"
    path.write_bytes(original)
    with pytest.raises(APIError, match="plan_stale") as stale:
        await apply(api, preview)
    assert stale.value.status == 409
    preview = await plan(api, {"/limit": 6})
    api.clock.advance(601)
    with pytest.raises(APIError, match="plan_expired") as expired:
        await apply(api, preview)
    assert expired.value.status == 409
    api.writer.validate = lambda: False
    with pytest.raises(APIError, match="config_invalid_after_write"):
        await apply(api, await plan(api, {"/limit": 6}))
    assert path.read_bytes() == original
    assert not (await call(api))["history"]


@pytest.fixture
async def running_plugin(api):
    h = host(api.home, clock=api.clock)
    h.configure_report(load_home(api.home))
    await enable(h, PID)
    runtime = SimpleNamespace(home=api.home, clock=api.clock, cid=CID, host=h, agent=None)

    async def request(cid, op, args, **kwargs):
        return await companion_operation(runtime, op, args)

    api.svc.rows[CID]["state"] = "running"
    api.svc.request = request
    api.svc.board = Board(api.home, api.clock, h.log)
    old = h.runtimes[CID, PID]
    old.plugin.schedule["completed"] = 7
    await old.ctx.state.set({"status": "ready"})
    try:
        yield h, old, api.svc.board.active
    finally:
        await h.close()


async def test_reload_stops_before_start_and_keeps_new_schedule(api, running_plugin):
    h, old, notices = running_plugin
    preview = await plan(api, {"/limit": 5})
    assert preview["effect"] == "hot"
    assert await apply(api, preview) == {"result": "applied"}
    current = h.runtimes[CID, PID]
    assert old.status == "disabled" and current.status == "active"
    assert current.reported_state is None
    assert old.plugin.peak == old.plugin.live == 1
    assert old.plugin.calls == [
        ("start", 3, None),
        ("stop", 3),
        ("start", 5, {"limit": 3, "completed": 7}),
    ]
    assert await current.storage.get("schedule") == {"limit": 5, "completed": 7}
    assert not notices


async def test_reload_recovers_previous_config_on_failure_then_resets(api, running_plugin):
    h, old, notices = running_plugin
    assert await apply(api, await plan(api, {"/limit": 9})) == {"result": "saved_not_applied"}
    restored = h.runtimes[CID, PID]
    assert old.status == "disabled" and restored is not old and h.is_active(CID, PID)
    assert old.plugin.peak == old.plugin.live == 1
    assert restored.ctx.config["limit"] == 3
    assert old.plugin.calls[-2:] == [("stop", 9), ("start", 3, {"limit": 3, "completed": 7})]
    assert await restored.storage.get("schedule") == {"limit": 3, "completed": 7}
    assert h.states[CID][PID] == {"status": "ready"}
    assert h.plugin_reason(CID, PID) == "ready" and "start_failed" not in h.plugin_warnings(CID)
    assert list(notices) == [f"saved_not_applied:{CID}:{PID}"]
    assert await apply(api, await plan(api, reset=["/limit"])) == {"result": "applied"}
    assert h.runtimes[CID, PID].ctx.config["limit"] == 2
    assert restored.status == "disabled" and not notices
    assert h.runtimes[CID, PID].reported_state is None
    assert "limit" not in h.settings[CID]["plugins"][PID]["config"]


async def test_reload_recovery_failure_uses_normal_start_failure(api, running_plugin):
    h, old, notices = running_plugin
    type(old.plugin).fail_recovery = True
    assert await apply(api, await plan(api, {"/limit": 9})) == {"result": "saved_not_applied"}
    failed = h.runtimes[CID, PID]
    assert not h.is_active(CID, PID) and failed.status == "start_failed"
    assert failed.failure_code == h.states[CID][PID]["code"] == "recovery_failed"
    assert failed.reported_state["status"] == "failed_trial"
    assert h.plugin_reason(CID, PID) == "start_failed"
    assert old.plugin.peak == 1 and old.plugin.live == 0
    assert await old.storage.get("schedule") == {"limit": 3, "completed": 7}
    assert list(notices) == [f"saved_not_applied:{CID}:{PID}"]


@pytest.mark.parametrize("late", ["before-trial", "during-recovery"])
async def test_reload_restores_current_report_despite_late_sdk_row(
    api, running_plugin, monkeypatch, late
):
    h, old, notices = running_plugin
    assert await apply(api, await plan(api, {"/limit": 5})) == {"result": "applied"}
    current = h.runtimes[CID, PID]
    assert current.reported_state is None
    await current.ctx.state.set(VIDEO)
    cls = type(current.plugin)
    start = cls.start

    async def delayed_start(self, ctx):
        await start(self, ctx)
        # Only recovery reaches this point. The trial raises during start.
        if late == "during-recovery":
            await old.ctx.state.set({"status": "ready"})

    monkeypatch.setattr(cls, "start", delayed_start)
    mark = len(h.events)
    if late == "before-trial":
        await old.ctx.state.set({"status": "ready"})
    assert await apply(api, await plan(api, {"/limit": 9})) == {"result": "saved_not_applied"}
    restored = h.runtimes[CID, PID]
    assert restored is not current and h.is_active(CID, PID)
    assert restored.ctx.config["limit"] == 5 and cls.peak == cls.live == 1
    assert await restored.storage.get("schedule") == {"limit": 5, "completed": 7}
    assert list(notices) == [f"saved_not_applied:{CID}:{PID}"]
    assert h.states[CID][PID] == {"status": "ready"}
    assert sum(e.name == "companion.state_changed" for e in h.events[mark:]) == 2
    assert (
        restored.reported_state == VIDEO and restored.reported_state is not current.reported_state
    )
    assert h.plugin_reason(CID, PID) == "unavailable"
    assert h.plugin_warnings(CID) == {"unavailable", "video_reader_unavailable"}


@pytest.fixture
async def recovery_host(tmp_path):
    plugin(
        tmp_path,
        PID,
        STATEFUL,
        hot_reload=True,
        config={"type": "object", "properties": {"limit": NUMBER}},
    )
    h = host(tmp_path)
    try:
        current = await enable(h, PID)
        trial = {"plugins": {PID: {"limit": 9}}, "config": {"plugins": {PID: {"enabled": True}}}}
        yield h, current, SimpleNamespace(valid=True, plugin_configs={CID: trial})
    finally:
        await h.close()


@pytest.mark.parametrize("stale", [False, True])
async def test_silent_recovery_never_borrows_a_raw_report(recovery_host, stale):
    h, old, trial = recovery_host
    if stale:
        await old.ctx.state.set(VIDEO)
        assert (await h.reconfigure(CID, PID))["outcome"] == "applied"
    assert h.runtimes[CID, PID].reported_state is None
    assert await h.apply_config(CID, PID, trial) == {"outcome": "rejected"}
    assert h.is_active(CID, PID) and h.runtimes[CID, PID].reported_state is None
    assert h.states[CID] == ({PID: VIDEO} if stale else {})
    assert h.plugin_reason(CID, PID) is None and not h.plugin_warnings(CID)


@pytest.mark.parametrize(
    "report,warnings",
    [
        ({"status": "ready"}, {"ready"}),
        ({"status": "unavailable", "reason": "other"}, {"unavailable"}),
        ({}, {"plugin_unavailable"}),
        (VIDEO, {"unavailable", "video_reader_unavailable"}),
    ],
)
async def test_recovery_own_report_wins_even_if_empty_or_equal(
    recovery_host, monkeypatch, report, warnings
):
    h, current, trial = recovery_host
    await current.ctx.state.set(VIDEO)
    cls = type(current.plugin)
    start = cls.start
    published = []

    async def reporting_start(self, ctx):
        await start(self, ctx)
        await ctx.state.set(report)
        published.append(h.states[CID][PID])
        await current.ctx.state.set({"status": "late"})

    monkeypatch.setattr(cls, "start", reporting_start)
    assert await h.apply_config(CID, PID, trial) == {"outcome": "rejected"}
    assert h.is_active(CID, PID) and h.states[CID][PID] == {"status": "late"}
    assert h.runtimes[CID, PID].reported_state is published[0]
    assert h.plugin_reason(CID, PID) == report.get("status")
    assert h.plugin_warnings(CID) == warnings


async def test_repeated_recovery_snapshots_stop_report_before_trial(recovery_host, monkeypatch):
    h, current, trial = recovery_host
    h.configure("companion_b")
    other = await enable(h, PID, "companion_b")
    await other.ctx.state.set({"status": "ready"})
    stop = current.plugin.stop
    cls = type(current.plugin)
    start = cls.start

    async def reporting_stop():
        await stop()
        await current.ctx.state.set({**VIDEO, "detail": {"sample": 1}})

    async def trial_with_late_report(self, ctx):
        if ctx.config["limit"] == 9:
            await current.ctx.state.set({"status": "late"})
        await start(self, ctx)

    monkeypatch.setattr(current.plugin, "stop", reporting_stop)
    monkeypatch.setattr(cls, "start", trial_with_late_report)
    assert await h.apply_config(CID, PID, trial) == {"outcome": "rejected"}
    assert await h.apply_config(CID, PID, trial) == {"outcome": "rejected"}
    report = h.runtimes[CID, PID].reported_state
    assert h.is_active(CID, PID) and report == h.states[CID][PID] == {
        **VIDEO,
        "detail": {"sample": 1},
    }
    assert report["detail"] is not h.states[CID][PID]["detail"]
    assert h.plugin_warnings(CID) == {"unavailable", "video_reader_unavailable"}
    assert h.runtimes["companion_b", PID] is other and h.plugin_warnings("companion_b") == {"ready"}


async def test_cancelled_recovery_does_not_inherit_previous_report(recovery_host, monkeypatch):
    h, current, trial = recovery_host
    await current.ctx.state.set(VIDEO)
    cls = type(current.plugin)
    start = cls.start

    async def cancel_recovery(self, ctx):
        await start(self, ctx)
        raise asyncio.CancelledError

    monkeypatch.setattr(cls, "start", cancel_recovery)
    with pytest.raises(asyncio.CancelledError):
        await h.apply_config(CID, PID, trial)
    assert not h.is_active(CID, PID) and h.runtimes[CID, PID].reported_state is None
    assert h.plugin_reason(CID, PID) is None and not h.plugin_warnings(CID)


async def test_reload_missing_dependency_leaves_running_state_untouched(tmp_path):
    plugin(tmp_path, "test-base")
    plugin(tmp_path, PID, hot_reload=True, dependencies={"test-base": {"version": ">=1"}})
    h = host(tmp_path)
    try:
        current = await enable(h, PID)
        await current.ctx.state.set({"status": "ready"})
        h.runtimes[CID, "test-base"].status = "start_failed"
        assert await h.apply_config(CID, PID, SimpleNamespace(valid=True)) == {
            "outcome": "rejected"
        }
        assert h.runtimes[CID, PID] is current and current.status == "active"
        assert h.states[CID][PID] == {"status": "ready"}
    finally:
        await h.close()


async def test_non_hot_config_requires_restart(api):
    path = api.home / "plugins" / PID / "plugin.json"
    manifest = json.loads(path.read_bytes())
    manifest["hot_reload"] = False
    path.write_text(json.dumps(manifest), encoding="utf8")
    api.svc.rows[CID]["state"] = "running"
    preview = await plan(api, {"/limit": 4})
    assert preview["effect"] == "restart"
    assert await apply(api, preview) == {"result": "restart_required"}


async def test_backup_validates_config_history_before_copy(api, tmp_path):
    from clytie.backup.deployment_capture import capture_deployment
    from clytie.backup.source import SourceError

    await apply(api, await plan(api, {"/text": "fictional-public"}))
    relative = f"companions/{CID}/config-history/changes.jsonl"
    work = tmp_path / "stage"
    capture_deployment(api.home, work, [CID], ROOT, lambda: None)
    assert (work / relative).read_bytes() == (api.home / relative).read_bytes()
    assert b"fake-secret" not in (work / relative).read_bytes()
    log = api.home / relative
    log.write_bytes(log.read_bytes().replace(b'"/text"', b'"/private_value"'))
    capture_deployment(api.home, tmp_path / "private", [CID], ROOT, lambda: None)
    assert (tmp_path / "private" / relative).read_bytes() == b""
    log.write_bytes(log.read_bytes() + b'{"invalid":true}\n')
    with pytest.raises(SourceError, match="opaque_configuration_history"):
        capture_deployment(api.home, tmp_path / "bad", [CID], ROOT, lambda: None)
    assert not (tmp_path / "bad" / relative).exists()


@pytest.mark.parametrize("change", ["readonly", "removed", "renamed", "complex"])
async def test_backup_skips_only_stale_change_rows(api, tmp_path, change):
    from clytie.backup.deployment_capture import capture_deployment

    plugin(api.home, "test-kept", config={"type": "object", "properties": {"limit": NUMBER}})
    companion = api.home / "companions" / CID / "companion.yaml"
    config = yaml.safe_load(companion.read_bytes())
    config["plugins"]["test-kept"] = {"enabled": True, "config": {"limit": 1}}
    write_yaml(companion, config)
    await apply(api, await plan(api, {"/text": "fictional-old", "/limit": 5}))
    await apply(api, await plan(api, {"/limit": 6}, pid="test-kept"))
    await apply(api, await plan(api, {"/flag": True}))
    relative = f"companions/{CID}/config-history/changes.jsonl"
    before = (api.home / relative).read_bytes()
    if change in {"removed", "renamed"}:
        # Exercise the log independently of historical YAML credential checks.
        history = (api.home / relative).parent
        saved = history.rename(tmp_path / "yaml-history")
        history.mkdir()
        (saved / "changes.jsonl").rename(api.home / relative)
    directory = api.home / "plugins" / PID
    if change == "removed":
        directory.rename(tmp_path / "uninstalled")
    else:
        path = directory / "plugin.json"
        manifest = json.loads(path.read_bytes())
        props = manifest["config"]["properties"]
        if change == "readonly":
            props["text"]["x-ui"] = {"readonly": True}
        elif change == "renamed":
            props["new_text"] = props.pop("text")
        else:
            props["text"] = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
        path.write_text(json.dumps(manifest), encoding="utf8")
    stage = tmp_path / "stage"
    capture_deployment(api.home, stage, [CID], ROOT, lambda: None)
    copied = (stage / relative).read_bytes()
    lines = before.splitlines(keepends=True)
    assert copied == (lines[1] if change == "removed" else lines[1] + lines[2])
    assert (api.home / relative).read_bytes() == before


async def test_backup_still_rejects_old_yaml_without_plugin_manifest(api, tmp_path):
    from clytie.backup.deployment_capture import capture_deployment

    await apply(api, await plan(api, {"/text": "fictional-old"}))
    (api.home / "plugins" / PID).rename(tmp_path / "uninstalled")
    with pytest.raises(ValueError, match="opaque_credential_config"):
        capture_deployment(api.home, tmp_path / "stage", [CID], ROOT, lambda: None)


async def test_history_and_plan_bind_actor_and_are_single_use(api):
    preview = await plan(api, {"/text": "fictional-value"})
    with pytest.raises(APIError, match="plan_stale"):
        await apply(api, preview, actor="cli")
    await apply(api, preview)
    with pytest.raises(APIError, match="plan_stale"):
        await apply(api, preview)
    history = api.home / "companions" / CID / "config-history/changes.jsonl"
    row = json.loads(history.read_bytes())
    row["extra"] = "fictional-history-private"
    history.write_text(json.dumps(row), encoding="utf8")
    with pytest.raises(APIError, match="config_not_writable"):
        await call(api)


async def test_stale_invalid_file_and_expiry_after_another_plan(api):
    path = api.home / "companions" / CID / "companion.yaml"
    preview = await plan(api, {"/limit": 5})
    api.clock.advance(601)
    second = await plan(api, {"/limit": 6})
    with pytest.raises(APIError, match="plan_expired"):
        await apply(api, preview)
    path.write_text("invalid: [", encoding="utf8")
    with pytest.raises(APIError, match="plan_stale"):
        await apply(api, second)


def test_sensitive_compositions_and_defaults_are_not_rendered():
    from clytie.config.plugin_fields import project, public_schema

    schema = {
        "type": "object",
        "properties": {"value": {"type": "string", "default": "fictional-private"}},
        "allOf": [{"properties": {"value": {CREDENTIAL_MARKER: True}}}],
    }
    assert not project(schema, {"value": "fictional-private"})
    assert "fictional-private" not in json.dumps(public_schema(schema))


def test_commented_sequence_is_not_replaced_destructively():
    from clytie.api.config_write import proposal_source

    source = "plugins:\n  sample:\n    config:\n      items:\n        - a # preserve\n        - b\n"
    with pytest.raises(APIError, match="config_not_writable"):
        proposal_source(source, "sample", None, {"items": ["c"]}, exact=True)


async def test_cookie_config_routes_check_csrf_and_record_server_actor(api):
    import secrets

    from aiohttp import ClientSession

    from clytie.api.server import Server

    server = Server(api.home, api.clock, api, api.svc.audit, {"port": 0})
    await server.start()
    base = f"http://127.0.0.1:{server.port}/api/v1"
    root = f"{base}/companions/{CID}/config"
    endpoint = f"{root}/plugins/{PID}"
    value = secrets.token_urlsafe(24)
    server.auth.set_password(value)
    try:
        async with ClientSession() as client:
            credentials = {}
            credentials["password"] = value
            async with client.post(base + "/auth/login", json=credentials) as login:
                session_id = login.cookies["clytie_session"].value
                csrf = (await login.json())["result"]["csrf"]
            headers = {}
            headers["Cookie"] = "clytie_session=" + session_id
            body = {"changes": {"/text": "fictional-value"}, "reset": []}
            async with client.post(endpoint + "/plan", json=body, headers=headers) as response:
                assert response.status == 403
            headers["X-Clytie-CSRF"] = csrf
            async with client.post(endpoint + "/plan", json=body, headers=headers) as response:
                assert response.status == 200
                plan_id = (await response.json())["result"]["plan_id"]
            async with client.post(
                root + "/apply", json={"plan_id": plan_id}, headers=headers
            ) as response:
                assert response.status == 200
            async with client.get(endpoint, headers=headers) as response:
                assert response.status == 200
                config = (await response.json())["result"]
                assert config["history"][0]["actor"] == "webui"
                assert config["effective"]["text"] == "fictional-value"
        audit = api.svc.audit.path.read_text(encoding="utf8")
        assert "fictional-value" not in audit and "/text" in audit
    finally:
        await server.close()


async def test_official_cross_field_validation_uses_merged_configuration(api):
    path = api.home / "companions" / CID / "companion.yaml"
    companion = yaml.safe_load(path.read_bytes())
    companion["plugins"]["social-feed"] = {"enabled": True, "config": {"max_daily": 2}}
    write_yaml(path, companion)
    assert load_home(api.home).valid
    with pytest.raises(APIError, match="config_invalid") as exc:
        await plan(api, {"/min_daily": 3}, pid="social-feed")
    assert exc.value.result["errors"][0]["pointer"] == "/plugins/social-feed/config/max_daily"
