"""U1a 清单和插件详情。虚构插件的入口一旦执行就会抛错。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.config import load_home
from clytie.plugin_host.manifests import ManifestError, discover, read_manifest
from clytie.supervisor.common import write

from .host_helpers import host, plugin
from .test_api_management import management
from .test_config import ROOT, make_home, write_yaml
from .test_host_discovery import make_manifest


@pytest.mark.parametrize("reason", ["文" * 61, "用途\n说明", "用途\r说明", "用途\u2028说明", 12])
def test_dependency_reason_must_be_a_short_line(tmp_path, reason):
    path = make_manifest(
        tmp_path, "sample-a", dependencies={"sample-b": {"version": ">=1", "reason": reason}}
    )
    with pytest.raises(ManifestError, match="/dependencies/sample-b/reason"):
        read_manifest(path, repo_root=ROOT)


def test_ui_hints_are_validated_only_on_schema_nodes(tmp_path):
    schema = {
        "type": "object",
        "x-ui": {"groups": [{"title": "时间", "keys": ["times"]}]},
        "properties": {
            "times": {"type": "array", "items": {"type": "string", "x-ui": {"widget": "time"}}},
        },
        "default": {"x-ui": {"widget": "ordinary data"}},
    }
    path = make_manifest(
        tmp_path,
        "sample-a",
        config=schema,
        requires={"sdk": ">=0.34,<1"},
        dependencies={"sample-b": {"version": ">=1", "reason": "文" * 60}},
    )
    read_manifest(path, repo_root=ROOT)
    schema["properties"]["times"]["items"]["x-ui"] = {"widget": "unknown"}
    path = make_manifest(tmp_path, "sample-a", config=schema)
    with pytest.raises(ManifestError, match="/config/properties/times/items/x-ui/widget"):
        read_manifest(path, repo_root=ROOT)


def test_official_ui_hints_and_credential_protection():
    manifests = discover(ROOT / "plugins", repo_root=ROOT)
    for pid, manifest in manifests.items():
        for key, field in manifest.data["config"].get("properties", {}).items():
            hints = field.get("x-ui", {})
            assert hints.get("label") and hints.get("help"), (pid, key)
            if key in {"credential", "api_key_ref", "github_credential"}:
                assert hints["readonly"] is True
            if key in {"conversation", "conversations"}:
                assert hints["hidden"] is True
    backends = manifests["image-gen"].data["config"]["properties"]["backends"]
    assert backends["items"]["properties"]["api_key_ref"]["x-ui"]["readonly"] is True
    assert manifests["local-whisper"].data["config"]["properties"]["device"]["type"] == "string"
    for pid, dep in (("comic-maker", "image-gen"), ("news-feeds", "proactive-chat")):
        assert manifests[pid].data["dependencies"][dep]["reason"]


def _home_with_related_plugins(tmp_path):
    home, _, instance, config = make_home(tmp_path)
    cid = "companion_a"
    root = home / "plugins"
    (tool,) = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())["contributes"][
        "tools"
    ]
    tool.update(name="sample_echo", ability={"name": "回声", "text": "回显示例文字"})
    make_manifest(
        root,
        "sample-tool",
        requires={"sdk": ">=0.28,<1"},
        permissions=["network", "media.inbound.read", "appearance.read"],
        hot_reload=True,
        contributes={
            "tools": [tool],
            "services": [
                {"name": "sample.echo", "version": "1", "methods": ["echo"], "handler": "echo"}
            ],
        },
        config={"type": "object", "properties": {"quiet": {"type": "boolean"}}},
    )
    make_manifest(root, "sample-optional")
    make_manifest(root, "sample-removed")
    make_manifest(
        root,
        "other-channel",
        category="channel",
        contributes={"channel": {"factory": "make_channel", "platform": "fictional"}},
    )
    instance["accounts"]["other_ref"] = {"channel": "other-channel", "account": "fictional_account"}
    config["channels"].append({"plugin": "other-channel", "account": "other_ref", "config": {}})
    write_yaml(home / "clytie.local.yaml", instance)
    make_manifest(
        root,
        "sample-writer",
        permissions=["feed.submit", "message.proactive"],
        dependencies={
            "sample-tool": {"version": ">=1"},
            "sample-optional": {"version": ">=1", "optional": True},
            "sample-removed": {"version": ">=1", "optional": True},
            "absent": {"version": ">=1", "optional": True},
        },
    )
    write(root / ".host/uninstalled.json", ["sample-removed"])
    config["plugins"].update(
        {
            "sample-tool": {
                "enabled": True,
                "approved_permissions": ["appearance.read"],
                "config": {},
            },
            "sample-writer": {"enabled": True, "config": {}},
            "sample-optional": {"enabled": False, "config": {}},
        }
    )
    config["proactive"] = {"tools": {"sample_echo": {"daily": 3}}}
    config["feed"] = {"account": config["channels"][0]["account"]}
    config["tool_scopes"] = {"sample_echo": {"private": ["owner"], "group": []}}
    write_yaml(home / "companions" / cid / "companion.yaml", config)
    report = load_home(home)
    assert report.valid, report.errors
    private = [*instance["accounts"], *(a["account"] for a in instance["accounts"].values())]
    return home, cid, config, private


@pytest.mark.parametrize("running", [False, True])
async def test_plugin_detail_uses_installed_manifests_and_scoped_permissions(tmp_path, running):
    home, cid, config, private = _home_with_related_plugins(tmp_path)
    api = management(home)
    if running:
        api.svc.rows[cid]["state"] = "running"
    api.transfer = AsyncMock(
        return_value=[
            {
                "id": "sample-tool",
                "enabled": True,
                "reason": "active",
                "version": "1.0.0",
                "backup": {"mode": "stateless", "supported": True, "reason": None},
            },
        ]
    )
    route = "/companions/<cid>/plugins"
    result = await api.call(route, {"cid": cid}, {}, {"detail": "1"}, "GET")
    schema = json.loads((ROOT / "schemas/api/plugin-details.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(result)
    assert not any(value in json.dumps(result) for value in private)
    rows = {item["id"]: item for item in result}
    assert "sample-removed" not in rows
    assert rows["fake-channel"]["source"] == "official"
    assert rows["fake-channel"]["config_reason"] == "bound_config"
    provider = rows["sample-tool"]
    assert provider["source"] == "third_party" and provider["config_editable"]
    assert provider["services"] == ["sample.echo"] and provider["hot_reload"]
    assert {p["name"]: p["status"] for p in provider["permissions"]} == {
        "network": "granted",
        "media.inbound.read": "pending",
        "appearance.read": "granted",
    }
    (ability,) = provider["tools"]
    assert (
        ability["name"] == "回声" and "主人" in ability["scope"] and "群里无人" in ability["scope"]
    )
    edges = rows["sample-writer"]["relations"]
    assert {e["id"] for e in edges} == {
        "sample-tool",
        "sample-optional",
        "fake-channel",
        "other-channel",
    }
    assert [e["id"] for e in edges if e["reason"] == "通过本体发动态，由它发出"] == ["fake-channel"]
    assert {e["id"] for e in edges if e["reason"] == "通过本体主动开口，由它发出"} == {
        "fake-channel",
        "other-channel",
    }
    assert all(e["direction"] == "out" for e in edges)
    assert {e["reason"] for e in edges} == {
        "缺了它就不能用。（插件没有写用途）",
        "有它时会用到。（插件没有写用途）",
        "主动开口时可以用，每天最多 3 次",
        "写动态时可以用，每天最多 3 次",
        "通过本体发动态，由它发出",
        "通过本体主动开口，由它发出",
    }
    assert {e["kind"] for e in edges} == {"required", "optional", "proactive", "core"}
    assert not next(e for e in edges if e["kind"] == "optional")["enabled"]
    assert any(e["direction"] == "in" and e["id"] == "sample-writer" for e in provider["relations"])
    assert any(e["name"] == "本体 · 对话" for e in provider["relations"])
    assert any(e["name"] == "本体 · 听语音" for e in rows["local-whisper"]["relations"])
    assert rows["local-whisper"]["category"] == "transcriber"
    assert any(e["name"] == "守护进程 · 通知" for e in rows["desktop-notifier"]["relations"])
    reason = next(e["reason"] for e in rows["comic-maker"]["relations"] if e["id"] == "image-gen")
    assert reason and "插件没有写用途" not in reason
    assert any(e["reason"] == reason for e in rows["image-gen"]["relations"])
    config.pop("feed")
    write_yaml(home / "companions" / cid / "companion.yaml", config)
    without_feed = await api.call(route, {"cid": cid}, {}, {"detail": "1"}, "GET")
    assert not any(value in json.dumps(without_feed) for value in private)
    writer = next(p for p in without_feed if p["id"] == "sample-writer")
    assert [e["reason"] for e in writer["relations"] if e["id"] == "fake-channel"] == [
        "通过本体主动开口，由它发出"
    ]
    if running:
        assert provider["reason"] == "active" and provider["backup"]["supported"]
        assert await api.call(route, {"cid": cid}, {}, {}, "GET") == api.transfer.return_value
    else:
        api.transfer.assert_not_awaited()


async def test_detail_rejects_unknown_companion(tmp_path):
    with pytest.raises(APIError, match="not_found"):
        await management(tmp_path).call(
            "/companions/<cid>/plugins", {"cid": "missing"}, {}, {"detail": "1"}, "GET"
        )


async def test_detail_does_not_claim_new_permission_before_restart(tmp_path):
    home, _, _, config = make_home(tmp_path)
    api = management(home)
    cid, pid = "companion_a", "sample-consent"
    plugin(home, pid, permissions=["appearance.read", "assets.write"])
    plugin(home, "sample-failed", source="raise RuntimeError('fictional failure')")
    path = home / "companions" / cid / "companion.yaml"
    config["plugins"][pid] = {"enabled": True, "config": {}}
    write_yaml(path, config)
    h = host(home, clock=api.clock)
    h.configure_report(load_home(home))
    runtime = SimpleNamespace(home=home, clock=api.clock, cid=cid, host=h)

    async def request(cid, op, args, **kwargs):
        return await companion_operation(runtime, op, args)

    api.svc.rows[cid]["state"] = "running"
    api.svc.request = request
    try:
        await h.apply(h.plan_start(cid, pid).plan_id)
        assert h.is_active(cid, pid)
        await h.apply(h.plan_start(cid, "sample-failed").plan_id)
        config["plugins"][pid]["approved_permissions"] = ["appearance.read"]
        write_yaml(path, config)
        route = "/companions/<cid>/plugins"
        result = await api.call(route, {"cid": cid}, {}, {"detail": "1"}, "GET")
        failed = next(row for row in result if row["id"] == "sample-failed")
        assert failed["reason"] == "start_failed" and not failed["enabled"]
        assert "fictional failure" not in json.dumps(result)
        item = next(row for row in result if row["id"] == pid)
        assert {p["name"]: p["status"] for p in item["permissions"]} == {
            "appearance.read": "restart",
            "assets.write": "granted",
        }
        plain = await api.call(route, {"cid": cid}, {}, {}, "GET")
        assert not any("granted_permissions" in row for row in plain)
    finally:
        await h.close()
