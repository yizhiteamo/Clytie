"""模型页与回复提示共用的离线写回流程。"""

import base64
import json
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from clytie.agent.appearance import load_appearance
from clytie.api.auth import APIError
from clytie.api.model_page import models_view
from clytie.api.plugin_config import view
from clytie.api.self_config import latest
from clytie.appearance import AppearanceFiles
from clytie.config.plugin_history import read_history
from clytie.supervisor.common import Audit

from .host_helpers import plugin
from .test_api_management import management
from .test_appearance_api import png
from .test_config import make_home, write_yaml

CID = "companion_a"
MODEL = {"type": "string", "x-ui": {"model": {"purpose": "测试"}}}
ATTENTION = "/attention/judge/model"
ARRAY = "/plugins/test-backends/config/options"


@pytest.fixture
def api(tmp_path):
    home, _, instance, config = make_home(tmp_path)
    plugin(
        home,
        "test-model",
        category="model",
        contributes={"model": {"factory": "build"}},
        config={
            "type": "object",
            "properties": {"variant": MODEL, "credential": {"type": "string"}},
        },
    )
    plugin(
        home,
        "other-model",
        category="model",
        contributes={"model": {"factory": "build"}},
        config={"type": "object", "properties": {"size": MODEL}, "required": ["size"]},
    )
    plugin(
        home,
        "test-backends",
        hot_reload=True,
        config={
            "type": "object",
            "properties": {
                "options": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "variant": MODEL,
                            "credential": {"type": "string"},
                        },
                    },
                }
            },
        },
    )
    config["model"] = {
        "plugin": "test-model",
        "config": {"variant": "chat", "credential": "fictional-private"},
    }
    config["plugins"]["other-model"] = {"enabled": True, "config": {"size": "regular"}}
    config["plugins"]["test-backends"] = {"enabled": True, "config": {}}
    instance["plugins"] = {
        "test-backends": {
            "config": {
                "options": [
                    {"variant": "first", "credential": "fictional-private"},
                    {"variant": "second"},
                ]
            }
        }
    }
    write_yaml(home / "companions" / CID / "companion.yaml", config)
    write_yaml(home / "clytie.local.yaml", instance)
    api = management(home)
    api.svc.audit = Audit(home, api.clock)
    api.svc.board = Mock()
    api.transfer = AsyncMock(return_value={"outcome": "applied"})
    api.svc.rows[CID]["state"] = "running"
    return api


def config_path(api):
    return api.home / "companions" / CID / "companion.yaml"


async def plan(api, edits, *, page="models", reset=()):
    return await api.plugin_config.plan_page(
        CID, page, {"changes": edits, "reset": list(reset)}, actor="webui"
    )


async def apply(api, preview):
    return await api.plugin_config.apply(CID, {"plan_id": preview["plan_id"]}, actor="webui")


async def test_separate_binding_uses_public_schema_and_resets_to_null(api):
    path = config_path(api)
    before = path.read_bytes()
    original = await plan(
        api, {ATTENTION + "/plugin": "other-model", ATTENTION + "/config/size": "small"}
    )
    assert path.read_bytes() == before
    assert (
        original["effect"] == "restart"
        and "换模型会影响回复的质量、速度和费用。" in original["messages"]
    )
    assert await apply(api, original) == {
        "result": "restart_required",
        "items": [
            {
                "target": "core",
                "id": None,
                "result": "restart_required",
                "changes": original["changes"],
            }
        ],
    }
    assert yaml.safe_load(path.read_bytes())["attention"]["judge"]["model"] == {
        "plugin": "other-model",
        "config": {"size": "small"},
    }
    assert view(api.home, CID, "other-model")["bindings"][0]["effective"] == {"size": "small"}
    follow = await plan(api, {ATTENTION: None})
    assert follow["changes"][0]["before"] == "other-model"
    await apply(api, follow)
    assert yaml.safe_load(path.read_bytes())["attention"]["judge"]["model"] is None
    separate = await plan(api, {ATTENTION + "/config/variant": "mini"})
    assert separate["changes"][0]["before"] == "chat"
    await apply(api, separate)
    assert yaml.safe_load(path.read_bytes())["attention"]["judge"]["model"]["config"] == {
        "variant": "mini"
    }
    api.transfer.assert_not_awaited()
    assert "fictional-private" not in json.dumps(original)


@pytest.mark.parametrize(
    "edits",
    [
        {"/model/plugin": "other-model"},
        {"/model/config/credential": "fictional"},
        {ATTENTION: {"plugin": "test-model", "config": {"credential": "fictional"}}},
        {ATTENTION + "/plugin": "other-model", ATTENTION + "/config/variant": "wrong-provider"},
        {ARRAY + "/2/variant": "extra"},
        {ARRAY + "/0/credential": "fictional"},
        {ARRAY: []},
        {"/audio/language": "example"},
    ],
)
async def test_model_plan_rejects_unlisted_paths_without_disclosing_siblings(api, edits):
    with pytest.raises(APIError, match="config_not_editable") as exc:
        await plan(api, edits)
    assert "fictional-private" not in str(exc.value.result)
    api.transfer.assert_not_awaited()


async def test_existing_array_keeps_private_siblings_and_hot_reloads(api):
    preview = await plan(api, {ARRAY + "/1/variant": "custom"})
    assert preview["changes"] == [
        dict(
            path=ARRAY + "/1/variant",
            before="second",
            before_source="instance",
            after="custom",
            after_source="companion",
        )
    ]
    assert await apply(api, preview) == {
        "result": "applied",
        "items": [
            {
                "target": "plugin",
                "id": "test-backends",
                "result": "applied",
                "changes": preview["changes"],
            }
        ],
    }
    api.transfer.assert_awaited_once()
    assert api.transfer.await_args.args[2]["pid"] == "test-backends"
    path = config_path(api)
    values = yaml.safe_load(path.read_bytes())["plugins"]["test-backends"]["config"]["options"]
    assert values == [
        {"variant": "first", "credential": "fictional-private"},
        {"variant": "custom"},
    ]
    history = read_history((path.parent / "config-history/changes.jsonl").read_bytes())
    assert (
        history[0]["items"][0]["id"] == "test-backends"
        and history[0]["items"][0]["changes"] == preview["changes"]
    )


async def test_reset_object_array_preserves_siblings_and_removes_redundant_override(api):
    path = config_path(api)
    raw = yaml.safe_load(path.read_bytes())
    raw["plugins"]["test-backends"]["config"]["options"] = [
        {"variant": "changed-first", "credential": "fictional-private"},
        {"variant": "changed-second"},
    ]
    write_yaml(path, raw)
    await apply(api, await plan(api, {}, reset=[ARRAY + "/0/variant"]))
    local = yaml.safe_load(path.read_bytes())["plugins"]["test-backends"]["config"]["options"]
    assert local == [
        {"variant": "first", "credential": "fictional-private"},
        {"variant": "changed-second"},
    ]
    last = await plan(api, {}, reset=[ARRAY + "/1/variant"])
    assert last["changes"][0]["after_source"] == "instance"
    await apply(api, last)
    assert yaml.safe_load(path.read_bytes())["plugins"]["test-backends"]["config"] == {}


async def test_reset_refuses_missing_index_even_if_manifest_has_a_longer_default(api):
    path = config_path(api)
    ref = api.home / "plugins/test-backends/plugin.json"
    manifest = json.loads(ref.read_bytes())
    manifest["config"]["properties"]["options"]["default"] = [{"variant": "default"}] * 3
    ref.write_text(json.dumps(manifest), encoding="utf8")
    raw = yaml.safe_load(path.read_bytes())
    raw["plugins"]["test-backends"]["config"]["options"] = [{"variant": "custom"} for _ in range(3)]
    write_yaml(path, raw)
    original = path.read_bytes()
    invalid = ARRAY + "/2/variant"
    with pytest.raises(APIError, match="config_invalid") as exc:
        await plan(api, {}, reset=[invalid])
    assert exc.value.result["errors"][0]["pointer"] == invalid
    assert path.read_bytes() == original


async def test_marked_string_array_items_edit_existing_indices_and_reset_to_default(api):
    path = config_path(api)
    plugin(
        api.home,
        "config",
        config={
            "type": "object",
            "properties": {"variants": {"type": "array", "default": ["default"], "items": MODEL}},
        },
    )
    raw = yaml.safe_load(path.read_bytes())
    raw["plugins"]["config"] = {"enabled": True, "config": {"variants": ["first"]}}
    write_yaml(path, raw)
    pointer = "/plugins/config/config/variants/0"
    await apply(api, await plan(api, {pointer: "second"}))
    assert yaml.safe_load(path.read_bytes())["plugins"]["config"]["config"] == {
        "variants": ["second"]
    }
    reset = await plan(api, {}, reset=[pointer])
    assert (
        reset["changes"][0]["after"] == "default"
        and reset["changes"][0]["after_source"] == "default"
    )
    await apply(api, reset)
    assert yaml.safe_load(path.read_bytes())["plugins"]["config"]["config"] == {}


async def test_reply_edits_preview_and_history_protect_text(api):
    notice = "虚构提示。"
    edits = {"/replies/source": "custom", "/replies/fallback_private": notice}
    preview = await plan(api, edits, page="replies")
    assert preview["changes"][1]["after"] == notice
    assert await apply(api, preview) == {
        "result": "restart_required",
        "items": [
            {
                "target": "core",
                "id": None,
                "result": "restart_required",
                "changes": preview["changes"],
            }
        ],
    }
    path = config_path(api)
    assert yaml.safe_load(path.read_bytes())["replies"]["fallback_private"] == notice
    raw = (path.parent / "config-history/changes.jsonl").read_bytes()
    history = read_history(raw)
    assert (
        history[0]["items"][0]["target"] == "core"
        and history[0]["items"][0]["changes"][1]["after"] is None
    )
    assert notice not in raw.decode() and notice not in api.svc.audit.path.read_text(
        encoding="utf8"
    )
    reset = await plan(api, {}, page="replies", reset=["/replies/fallback_private"])
    assert reset["changes"][0]["after_source"] == "default"
    await apply(api, reset)
    assert "fallback_private" not in yaml.safe_load(path.read_bytes())["replies"]
    for value in ("x" * 201, False):
        with pytest.raises(APIError, match="config_invalid") as exc:
            await plan(api, {"/replies/fallback_private": value}, page="replies")
        assert exc.value.result["errors"][0]["pointer"] == "/replies/fallback_private"
    with pytest.raises(APIError, match="config_not_editable"):
        await plan(api, {"/replies/flag": True}, page="replies")


async def test_plan_stale_expired_and_rollback(api):
    path = config_path(api)
    edits = {"/model/config/variant": "new"}
    preview = await plan(api, edits)
    original = path.read_bytes() + b"# fixture change\n"
    path.write_bytes(original)
    with pytest.raises(APIError, match="plan_stale"):
        await apply(api, preview)
    preview = await plan(api, edits)
    api.clock.advance(601)
    with pytest.raises(APIError, match="plan_expired"):
        await apply(api, preview)
    api.writer.validate = lambda: False
    with pytest.raises(APIError, match="config_invalid_after_write"):
        await apply(api, await plan(api, edits))
    assert path.read_bytes() == original
    assert not (path.parent / "config-history/changes.jsonl").exists()


@pytest.mark.parametrize(
    "suffix",
    [
        b"\nreplies: [\n",
        b"\nx-private: &example {}\nx-other: *example\n",
        b"\nreplies:\n  fallback_private: {credential: private-fixture}\n",
    ],
)
async def test_reply_plan_refuses_unsafe_source_without_exposing_previous_data(api, suffix):
    path = config_path(api)
    original = path.read_bytes() + suffix
    path.write_bytes(original)
    with pytest.raises(APIError, match="config_(not_writable|invalid)") as error:
        await plan(api, {"/replies/fallback_private": "example"}, page="replies")
    assert "private-fixture" not in str(error.value.result)
    assert path.read_bytes() == original


async def test_chat_model_plan_estimates_only_an_uncached_appearance_check(api):
    files = AppearanceFiles(api.home, CID, api.clock)
    files.change(
        "add", {"content": base64.b64encode(png()).decode(), "label": "测试", "state": "current"}
    )
    edits = {"/model/config/variant": "other"}
    messages = (await plan(api, edits))["messages"]
    assert any("2256 token" in message for message in messages)
    profile, _ = load_appearance(files)
    files.check_path.parent.mkdir(exist_ok=True)
    files.check_path.write_text(
        json.dumps(
            {
                "fingerprint": profile.fingerprint,
                "checked": [1],
                "result": {"state": "passed", "notes": 0},
            }
        ),
        encoding="utf8",
    )
    assert (await plan(api, edits))["messages"] == [messages[0]]
    api.transfer.assert_not_awaited()


@pytest.mark.parametrize("running,fail", [(True, False), (True, True), (False, False)])
async def test_mixed_page_saves_once_and_records_each_reload(api, running, fail):
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    for pid, hot in (("core", True), ("test-static", False)):
        plugin(
            api.home,
            pid,
            hot_reload=hot,
            config={"type": "object", "properties": {"variant": MODEL}},
        )
        config["plugins"][pid] = {"enabled": True, "config": {}}
    write_yaml(path, config)
    api.svc.rows[CID]["state"] = "running" if running else "stopped"
    api.transfer.side_effect = [
        RuntimeError("fixture") if fail else {"outcome": "applied"},
        {"outcome": "applied"},
    ]
    edits = {
        "/model/config/variant": "updated",
        ARRAY + "/0/variant": "updated",
        "/plugins/core/config/variant": "updated",
        "/plugins/test-static/config/variant": "updated",
    }
    preview = await plan(api, edits)
    expected = {
        None: "restart_required",
        "test-backends": "saved_not_applied" if fail else "applied",
        "core": "applied",
        "test-static": "restart_required",
    }
    if not running:
        expected = dict.fromkeys(expected, "saved")
    result = "saved_not_applied" if fail else "restart_required" if running else "saved"
    assert {i["id"]: i["result"] for i in preview["items"]} == {
        pid: "stopped" if not running else "restart" if code == "restart_required" else "hot"
        for pid, code in expected.items()
    }
    outcome = await apply(api, preview)
    assert (
        outcome["result"] == result and {i["id"]: i["result"] for i in outcome["items"]} == expected
    )
    assert [(i["target"], i["id"]) for i in outcome["items"]] == [
        ("core", None),
        ("plugin", "test-backends"),
        ("plugin", "core"),
        ("plugin", "test-static"),
    ]
    assert [c.args[2]["pid"] for c in api.transfer.await_args_list] == (
        ["test-backends", "core"] if running else []
    )
    assert len(list((path.parent / "config-history").glob("companion.yaml.*"))) == 1
    records = read_history((path.parent / "config-history/changes.jsonl").read_bytes())
    assert len(records) == 1 and records[0]["items"] == outcome["items"]
    assert {e["path"] for item in records[0]["items"] for e in item["changes"]} == set(edits)
    assert latest(records, "core", "/variant")["result"] == expected["core"]
    assert latest(records, "core", "/model/config/variant") is None
    assert latest(records, "missing-plugin", "/variant") is None
    legacy = {
        "at": records[0]["at"],
        "actor": "webui",
        "plan_id": "a" * 32,
        "result": "saved",
        "plugin_id": "core",
        "changes": [
            {
                "path": "/legacy",
                "before": None,
                "after": "old",
                "before_source": None,
                "after_source": "companion",
            }
        ],
    }
    combined = read_history((json.dumps(legacy) + "\n" + json.dumps(records[0])).encode())
    assert latest(combined, "core", "/legacy") == legacy
    targets = [json.loads(line)["target"] for line in api.svc.audit.path.read_bytes().splitlines()]
    assert {(t["target"], t["id"]) for t in targets} == {
        (i["target"], i["id"]) for i in outcome["items"]
    }
    assert len(api.svc.audit.path.read_bytes().splitlines()) == len(expected)
    assert "updated" not in api.svc.audit.path.read_text(encoding="utf8")
    detail = view(api.home, CID, "test-backends")["history"][0]
    assert detail["result"] == expected["test-backends"]
    assert [edit["path"] for edit in detail["changes"]] == ["/options/0/variant"]


async def test_select_transcriber_requires_enable_and_grant(api):
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    pid = "test-transcriber"
    plugin(
        api.home,
        pid,
        contributes={"transcriber": {"factory": "build"}},
        permissions=["network.public", "audio.upload"],
    )
    for setting, reason in [
        ({"enabled": False}, "not_enabled"),
        ({"enabled": True}, "permission_pending"),
    ]:
        config["plugins"][pid] = {**setting, "config": {}}
        write_yaml(path, config)
        with pytest.raises(APIError, match="config_invalid") as exc:
            await plan(api, {"/audio/transcriber": pid})
        assert exc.value.result["errors"][0]["code"] == reason
    config["plugins"][pid]["approved_permissions"] = ["audio.upload"]
    write_yaml(path, config)
    assert (await apply(api, await plan(api, {"/audio/transcriber": pid})))[
        "result"
    ] == "restart_required"
    assert (await apply(api, await plan(api, {"/audio/transcriber": None})))[
        "result"
    ] == "restart_required"


async def test_select_video_reader_requires_enable_and_grant(api):
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    pid = "test-reader"
    plugin(
        api.home,
        pid,
        contributes={"video_reader": {"factory": "build"}},
        permissions=["network.public", "video.upload"],
    )
    for setting, reason in [
        ({"enabled": False}, "not_enabled"),
        ({"enabled": True}, "permission_pending"),
    ]:
        config["plugins"][pid] = {**setting, "config": {}}
        write_yaml(path, config)
        with pytest.raises(APIError, match="config_invalid") as exc:
            await plan(api, {"/video/reader": pid})
        assert exc.value.result["errors"][0]["code"] == reason
    config["plugins"][pid]["approved_permissions"] = ["video.upload"]
    write_yaml(path, config)
    assert (await apply(api, await plan(api, {"/video/reader": pid, "/video/daily_minutes": 0})))[
        "result"
    ] == "restart_required"

    def reader():
        return next(
            row for row in models_view(api.home, CID)["rows"] if row["kind"] == "video_reader"
        )

    assert reader()["plugin_id"] == pid
    assert reader()["daily_minutes"] == 0
    assert (await apply(api, await plan(api, {"/video/reader": None})))[
        "result"
    ] == "restart_required"
    assert reader()["plugin_id"] is None


async def test_video_fetcher_plan_toggle_and_validation(api):
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    pid = "test-fetcher"
    plugin(
        api.home,
        pid,
        contributes={"video_fetcher": {"factory": "build"}},
        permissions=["network.public"],
    )
    for enabled in (False, True):
        config["plugins"][pid] = {"enabled": enabled, "config": {}}
        write_yaml(path, config)
        page = models_view(api.home, CID)
        assert next(x for x in page["video_fetchers"] if x["id"] == pid)["enabled"] == enabled
        if not enabled:
            with pytest.raises(APIError, match="config_invalid"):
                await plan(api, {"/video/fetcher": pid})
    for value in (pid, None):
        assert (await apply(api, await plan(api, {"/video/fetcher": value})))[
            "result"
        ] == "restart_required"
        assert (
            next(r for r in models_view(api.home, CID)["rows"] if r["kind"] == "video_reader")[
                "fetcher"
            ]
            == value
        )
