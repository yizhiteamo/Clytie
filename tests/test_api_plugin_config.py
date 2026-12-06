"""U1a 配置读取、计划、写回和运行中切换。"""

import json
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.config import load_home
from clytie.supervisor.common import Audit

from .host_helpers import ROOT, SOURCE, enable, host, plugin
from .test_api_management import management
from .test_config import make_home, write_yaml

CID, PID = "companion_a", "test-settings"
GET = "/companions/<cid>/config/plugins/<pid>"
PLAN = GET + "/plan"
APPLY = "/companions/<cid>/config/apply"
CREDENTIAL_MARKER = "x-clytie-secret"
NUMBER = {"type": "integer", "minimum": 0, "maximum": 9, "default": 1}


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
        source=SOURCE.replace("self.seen = []", "if ctx.config['limit'] == 9: raise ValueError()"),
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


async def test_reload_keeps_previous_runtime_on_failure_then_resets(api):
    h = host(api.home, clock=api.clock)
    h.configure_report(load_home(api.home))
    await enable(h, PID)
    runtime = SimpleNamespace(home=api.home, clock=api.clock, cid=CID, host=h, agent=None)
    notices = []

    async def request(cid, op, args, **kwargs):
        return await companion_operation(runtime, op, args)

    api.svc.rows[CID]["state"] = "running"
    api.svc.request = request
    api.svc.board = SimpleNamespace(config_result=lambda *args: notices.append(args))
    try:
        old = h.runtimes[CID, PID]
        preview = await plan(api, {"/limit": 9})
        assert preview["effect"] == "hot"
        assert await apply(api, preview) == {"result": "saved_not_applied"}
        assert h.runtimes[CID, PID] is old and old.status == "active"
        assert old.ctx.config["limit"] == 3
        assert notices == [(CID, PID, "saved_not_applied")]
        assert await apply(api, await plan(api, reset=["/limit"])) == {"result": "applied"}
        assert h.runtimes[CID, PID].ctx.config["limit"] == 2
        assert old.status == "disabled" and notices[-1] == (CID, PID, "applied")
        assert "limit" not in h.settings[CID]["plugins"][PID]["config"]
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
    with pytest.raises(SourceError, match="opaque_configuration_history"):
        capture_deployment(api.home, tmp_path / "bad", [CID], ROOT, lambda: None)
    assert not (tmp_path / "bad" / relative).exists()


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
