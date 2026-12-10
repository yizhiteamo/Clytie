"""模型页只从本机配置投影用于选模型的字段。"""

import json

import pytest

from .host_helpers import plugin
from .test_config import make_home, write_yaml

CID = "companion_a"


def marker(purpose):
    return {"type": "string", "x-ui": {"model": {"purpose": purpose}, "suggestions": ["compact"]}}


def test_models_list_binding_sources_existing_backend_indices_and_privacy(tmp_path):
    from clytie.api.model_page import models_view

    home, _, instance, config = make_home(tmp_path)
    plugin(
        home,
        "sample-chat",
        category="model",
        contributes={"model": {"factory": "Model"}},
        config={"type": "object", "properties": {"variant": marker("模型")}},
    )
    fields = {"name": marker("画图"), "api_key_ref": marker("画图")}
    plugin(
        home,
        "sample-art",
        hot_reload=True,
        config={
            "type": "object",
            "properties": {
                "backends": {"type": "array", "items": {"type": "object", "properties": fields}}
            },
        },
    )
    plugin(
        home, "sample-off", config={"type": "object", "properties": {"variant": marker("不展示")}}
    )
    config["model"] = {"plugin": "sample-chat", "config": {"variant": "custom"}}
    config["plugins"]["sample-art"] = {"enabled": True, "config": {}}
    config["plugins"]["sample-off"] = {"enabled": False, "config": {}}
    instance.setdefault("plugins", {})["sample-art"] = {
        "config": {
            "backends": [{"name": "first", "api_key_ref": "fictional-secret"}, {"name": "second"}]
        }
    }
    write_yaml(home / "clytie.local.yaml", instance)
    config.setdefault("attention", {}).setdefault("judge", {})["model"] = None
    write_yaml(home / "companions" / CID / "companion.yaml", config)
    stopped = models_view(home, CID, running=False)
    assert all(row["effect"] == "stopped" for row in stopped["rows"])
    view = models_view(home, CID)
    rows = {row["kind"]: row for row in view["rows"] if row["kind"] != "plugin"}
    for kind in ("chat", "attention", "recollect"):
        (field,) = rows[kind]["fields"]
        assert (field["value"], field["source"]) == ("custom", "bound")
        assert field["suggestions"] == ["compact"]
    assert rows["chat"]["fields"][0]["resettable"] is True
    assert rows["attention"]["fields"][0]["resettable"] is False
    assert rows["recollect"]["fields"][0]["resettable"] is False
    assert rows["attention"]["follow_chat"] and rows["recollect"]["follow_chat"]
    assert rows["attention"]["source"] == "companion"
    assert rows["recollect"]["source"] == "default"
    assert rows["transcriber"]["plugin_id"] is None
    (art,) = (row for row in view["rows"] if row["purpose"] == "画图")
    assert [(f["path"], f["value"], f["source"], f["indices"]) for f in art["fields"]] == [
        ("/plugins/sample-art/config/backends/0/name", "first", "instance", [0]),
        ("/plugins/sample-art/config/backends/1/name", "second", "instance", [1]),
    ]
    assert art["effect"] == "hot"
    assert all(not field["resettable"] for field in art["fields"])
    # A companion array override is independent of identical values in the instance layer.
    config["plugins"]["sample-art"]["config"]["backends"] = [{"name": "first"}]
    write_yaml(home / "companions" / CID / "companion.yaml", config)
    overridden = next(row for row in models_view(home, CID)["rows"] if row["purpose"] == "画图")
    assert overridden["fields"][0]["resettable"] is True
    rendered = json.dumps(view, ensure_ascii=False)
    for hidden in ("sample-off", "api_key_ref", "fictional-secret", "example_bot"):
        assert hidden not in rendered


def test_models_view_rejects_invalid_field_shape(tmp_path):
    from clytie.api.auth import APIError
    from clytie.api.model_page import models_view

    home, _, _, config = make_home(tmp_path)
    plugin(
        home,
        "sample-model",
        category="model",
        contributes={"model": {"factory": "Model"}},
        config={"type": "object", "properties": {"variant": marker("模型")}},
    )
    config["model"] = {"plugin": "sample-model", "config": {"variant": {"private": "fictional"}}}
    write_yaml(home / "companions" / CID / "companion.yaml", config)
    with pytest.raises(APIError) as exc:
        models_view(home, CID)
    assert exc.value.code == "config_invalid"
    assert "fictional" not in str(exc.value)


def test_transcriber_choices_include_installed_and_explain_unavailable(tmp_path):
    from clytie.api.model_page import models_view

    home, _, _, config = make_home(tmp_path)
    for pid, perms in [
        ("sample-local", []),
        ("sample-cloud", ["network", "audio.upload"]),
        ("sample-old", ["network.public"]),
    ]:
        plugin(
            home,
            pid,
            permissions=perms,
            contributes={"transcriber": {"factory": "transcribe"}},
            config={"type": "object", "properties": {"model": marker("转写")}},
        )
        config["plugins"][pid] = {"enabled": pid != "sample-local", "config": {}}
    write_yaml(home / "companions" / CID / "companion.yaml", config)
    choices = {c["id"]: c for c in models_view(home, CID)["transcribers"]}
    assert choices["sample-local"]["reason"] == "not_enabled"
    assert choices["sample-cloud"]["reason"] == "permission_pending"
    assert choices["sample-old"]["reason"] == "audio_upload_undeclared"
    assert "fake-channel" not in choices


def test_backup_keeps_model_changes_and_omits_private_reply_text(tmp_path):
    from clytie.backup.deployment_capture import capture_deployment

    from .host_helpers import ROOT

    home, _, _, config = make_home(tmp_path)
    plugin(
        home,
        "sample-chat",
        category="model",
        contributes={"model": {"factory": "Model"}},
        config={
            "type": "object",
            "properties": {"variant": marker("模型"), "api_key_ref": marker("模型")},
        },
    )
    config["model"] = {"plugin": "sample-chat", "config": {"variant": "compact"}}
    write_yaml(home / "companions" / CID / "companion.yaml", config)
    relative = f"companions/{CID}/config-history/changes.jsonl"
    history = home / relative
    history.parent.mkdir()

    def entry(path, value):
        edit = dict(
            path=path, before=None, after=value, before_source=None, after_source="companion"
        )
        return dict(
            at="2026-01-01T00:00:00+00:00",
            actor="webui",
            plan_id="a" * 32,
            result="restart_required",
            items=[dict(target="core", id=None, result="restart_required", changes=[edit])],
        )

    rows = [
        entry("/model/config/variant", "compact"),
        entry("/replies/fallback_private", None),
        entry("/model/config/api_key_ref", "fictional-secret"),
        entry("/replies/source", "fictional text"),
    ]
    history.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    stage = tmp_path / "stage"
    capture_deployment(home, stage, [CID], ROOT, lambda: None)
    assert [json.loads(line) for line in (stage / relative).read_bytes().splitlines()] == rows[:2]
