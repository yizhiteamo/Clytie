"""U1c 模型字段既可以接受自填值，也只能由主人修改。"""

import json
from datetime import datetime, timezone

import pytest

from clytie.config import load_home
from clytie.config.self_config import adjustable_nodes
from clytie.plugin_host.manifests import ManifestError, read_manifest

from .test_config import ROOT, make_home, write_yaml
from .test_host_discovery import make_manifest


def read_field(tmp_path, node, **group):
    schema = {"type": "object", **group, "properties": {"variant": node}}
    return read_manifest(make_manifest(tmp_path, "sample", config=schema), repo_root=ROOT)


def test_model_marker_accepts_suggestion_limits_and_blocks_inherited_adjustment(tmp_path):
    node = {
        "type": "string",
        "enum": ["tiny", "large"],
        "x-ui": {"model": {"purpose": "搜索"}, "suggestions": ["z" * 64] * 20},
    }
    manifest = read_field(tmp_path, node, **{"x-companion": {"adjustable": True}})
    assert "/variant" not in adjustable_nodes(manifest.data["config"])


@pytest.mark.parametrize(
    "node",
    [
        {"type": "integer", "x-ui": {"model": {"purpose": "搜索"}}},
        {"type": "string", "x-ui": {"suggestions": ["a"] * 21}},
        {"type": "string", "x-ui": {"suggestions": ["a" * 65]}},
        {"type": "string", "x-ui": {"model": {}}},
        {
            "type": "string",
            "enum": ["a"],
            "x-ui": {"model": {"purpose": "搜索"}},
            "x-companion": {"adjustable": True},
        },
    ],
)
def test_invalid_model_page_marker_rejected(tmp_path, node):
    with pytest.raises(ManifestError):
        read_field(tmp_path, node)


@pytest.mark.parametrize("full", [False, True])
def test_attention_and_recollection_inherit_chat_binding(tmp_path, full):
    home, repo, _, config = make_home(tmp_path)
    path = repo / "plugins/fake-model/plugin.json"
    manifest = json.loads(path.read_text(encoding="utf8"))
    manifest["contributes"] = {"model": {"factory": "FakeModel"}}
    manifest["config"] = {
        "type": "object",
        "properties": {"mode": {"type": "string"}, "service": {"type": "string"}},
        "required": ["mode", "service"],
    }
    path.write_text(json.dumps(manifest), encoding="utf8")
    config["model"]["config"] = {"mode": "chat", "service": "original"}
    override = {"mode": "other"}
    if full:
        override["service"] = "explicit"
    binding = {"plugin": "fake-model", "config": override}
    config["attention"] = {"judge": {"model": binding}}
    config.setdefault("memory", {})["recollect"] = {"model": binding}
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    report = load_home(home, repo_root=repo)
    assert report.valid, report.errors
    settings = report.plugin_configs["companion_a"]
    for key in ("attention_model", "recollect_model"):
        assert dict(settings[key]) == {
            "mode": "other",
            "service": "explicit" if full else "original",
        }
    assert settings["model"]["mode"] == "chat"


@pytest.mark.parametrize(
    "enabled,implements_model,valid",
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (None, True, False),
    ],
)
def test_attention_other_plugin_must_be_enabled_and_implement_model(
    tmp_path, enabled, implements_model, valid
):
    home, repo, _, config = make_home(tmp_path)
    make_manifest(
        home / "plugins",
        "other",
        category="model",
        contributes={"model": {"factory": "make"}} if implements_model else {},
        config={
            "type": "object",
            "properties": {"variant": {"type": "string"}},
            "required": ["variant"],
        },
    )
    if enabled is not None:
        config["plugins"]["other"] = {"enabled": enabled, "config": {}}
    config["attention"] = {
        "judge": {"model": {"plugin": "other", "config": {"variant": "compact"}}}
    }
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    report = load_home(home, repo_root=repo)
    assert report.valid is valid, report.errors
    if valid:
        assert dict(report.plugin_configs["companion_a"]["attention_model"]) == {
            "variant": "compact"
        }


@pytest.mark.parametrize(
    "pid,purpose,keys",
    [
        ("openai-api", "模型", ["model", "reasoning_effort"]),
        ("web-tools", "搜索", ["model", "reasoning_effort"]),
        ("image-gen", "画图", ["model", "quality"]),
        ("local-whisper", "转写", ["model"]),
        ("openai-transcribe", "转写", ["model"]),
    ],
)
def test_official_model_fields_and_suggestions(pid, purpose, keys):
    manifest = read_manifest(ROOT / "plugins" / pid / "plugin.json", repo_root=ROOT)
    assert manifest.data["requires"]["sdk"] == (
        ">=0.43,<1.0" if pid in {"web-tools", "openai-api"} else ">=0.37,<1.0"
    )
    fields = manifest.data["config"]["properties"]
    if pid == "image-gen":
        fields = fields["backends"]["items"]["properties"]
    assert {k for k, field in fields.items() if "model" in field.get("x-ui", {})} == set(keys)
    for key in keys:
        node = fields[key]
        assert node["x-ui"]["model"]["purpose"] == purpose
        assert node.get("enum") or node["x-ui"]["suggestions"]


async def test_companion_setting_service_denies_model_and_reply_paths(tmp_path):
    from clytie.api.auth import APIError
    from clytie.api.self_config import Settings

    from .host_helpers import plugin

    home, _, _, config = make_home(tmp_path)
    plugin(
        home,
        "sample-style",
        config={
            "type": "object",
            "properties": {
                "quiet": {"type": "boolean", "x-companion": {"adjustable": True}},
                "variant": {"type": "string", "x-ui": {"model": {"purpose": "搜索"}}},
            },
        },
    )
    config["plugins"]["sample-style"] = {"enabled": True, "config": {"quiet": False}}
    config["self_config"] = {"allow": {"sample-style": {"/quiet": {}}}}
    path = home / "companions/companion_a/companion.yaml"
    write_yaml(path, config)
    before = path.read_bytes()
    service = Settings(home, "companion_a", datetime(2027, 1, 1, tzinfo=timezone.utc))
    for pid, field in [
        ("sample-style", "/variant"),
        ("core", "/model/config/model"),
        ("core", "/attention/judge/model"),
        ("core", "/memory/recollect/model"),
        ("core", "/audio/transcriber"),
        ("core", "/replies/source"),
        ("core", "/replies/network_wait_private"),
        ("core", "/replies/fallback_private"),
    ]:
        with pytest.raises(APIError) as exc:
            await service.mutate(
                None,
                "companion_a",
                {
                    "action": "change",
                    "plugin": pid,
                    "path": field,
                    "value": "sample",
                    "asked_by_owner": True,
                    "reason": "sample",
                },
                True,
                {},
            )
        assert exc.value.code == "not_allowed"
    assert path.read_bytes() == before
