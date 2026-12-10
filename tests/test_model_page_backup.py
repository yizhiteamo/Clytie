"""模型页的新旧修改记录经过备份时，只保存可核对的公开字段。"""

import json

import pytest
import yaml

from clytie.backup.deployment_capture import capture_deployment
from clytie.backup.source import SourceError

from .host_helpers import ROOT, plugin
from .test_api_model_plans import ARRAY, ATTENTION, CID, MODEL, apply, config_path, plan
from .test_api_model_plans import api as model_api  # noqa: F401
from .test_config import write_yaml


@pytest.fixture
def api(model_api):  # noqa: F811
    return model_api


def read_backup(api, stage):
    relative = f"companions/{CID}/config-history/changes.jsonl"
    capture_deployment(api.home, stage, [CID], ROOT, lambda: None)
    return [json.loads(line) for line in (stage / relative).read_bytes().splitlines()]


async def test_backup_keeps_each_mixed_model_plan_as_one_record(api, tmp_path):
    preview = await plan(api, {"/model/config/variant": "custom", ARRAY + "/1/variant": "compact"})
    await apply(api, preview)
    await apply(api, await plan(api, {ARRAY + "/0/variant": "standard"}))
    await apply(
        api,
        await plan(
            api, {"/replies/network_wait_private": "fictional-private-text"}, page="replies"
        ),
    )
    rows = read_backup(api, tmp_path / "stage")
    assert len(rows) == 3
    assert [[(i["target"], i["id"], i["result"]) for i in row["items"]] for row in rows] == [
        [("core", None, "restart_required"), ("plugin", "test-backends", "applied")],
        [("plugin", "test-backends", "applied")],
        [("core", None, "restart_required")],
    ]
    assert [e["path"] for i in rows[0]["items"] for e in i["changes"]] == [
        "/model/config/variant",
        ARRAY + "/1/variant",
    ]
    reply = rows[2]["items"][0]["changes"][0]
    assert reply["before"] is None and reply["after"] is None
    assert "fictional-private" not in json.dumps(rows)


async def test_mixed_core_and_same_named_plugin_remain_separate_in_backup(api, tmp_path):
    plugin(
        api.home,
        "core",
        hot_reload=True,
        config={"type": "object", "properties": {"choice": MODEL}},
    )
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    config["plugins"]["core"] = {"enabled": True, "config": {"choice": "initial"}}
    write_yaml(path, config)
    await apply(
        api,
        await plan(
            api, {"/model/config/variant": "mini", "/plugins/core/config/choice": "compact"}
        ),
    )
    (row,) = read_backup(api, tmp_path / "stage")
    assert [(i["target"], i["id"], i["result"], i["changes"][0]["path"]) for i in row["items"]] == [
        ("core", None, "restart_required", "/model/config/variant"),
        ("plugin", "core", "applied", "/plugins/core/config/choice"),
    ]


async def test_backup_tracks_previous_separate_provider_after_return_to_chat(api, tmp_path):
    await apply(
        api,
        await plan(api, {ATTENTION + "/plugin": "other-model", ATTENTION + "/config/size": "mini"}),
    )
    await apply(api, await plan(api, {ATTENTION + "/config/size": "compact"}))
    await apply(api, await plan(api, {ATTENTION: None}))
    rows = read_backup(api, tmp_path / "stage")
    assert len(rows) == 3
    assert [edit["after"] for edit in rows[0]["items"][0]["changes"]] == ["other-model", "mini"]
    assert rows[1]["items"][0]["changes"][0]["before"] == "mini"
    assert rows[2]["items"][0]["changes"][0]["after"] is None


@pytest.mark.parametrize(
    "path,value",
    [
        (ARRAY + "/0/credential", "fictional-secret"),
        (ARRAY + "/2/variant", "fictional-secret"),
        ("/model/config/credential", "fictional-secret"),
        ("/replies/source", "fictional-secret"),
        ("/audio/transcriber", "test-model"),
        (ATTENTION + "/plugin", "test-backends"),
    ],
)
async def test_backup_drops_entire_record_with_private_or_invalid_value(api, tmp_path, path, value):
    await apply(
        api, await plan(api, {"/model/config/variant": "mini", ARRAY + "/1/variant": "compact"})
    )
    history = config_path(api).parent / "config-history/changes.jsonl"
    valid = json.loads(history.read_bytes())
    forged = json.loads(history.read_bytes())
    target = 1 if path.startswith("/plugins/") else 0
    forged["items"][target]["changes"][0].update(path=path, after=value)
    history.write_text(json.dumps(valid) + "\n" + json.dumps(forged) + "\n", encoding="utf-8")
    assert read_backup(api, tmp_path / "stage") == [valid]


@pytest.mark.parametrize(
    "corruption", ["extra_target", "wrong_owner", "private_reply", "invalid_value"]
)
async def test_backup_rejects_structurally_forged_history(api, tmp_path, corruption):
    await apply(
        api, await plan(api, {"/replies/fallback_private": "fictional reply"}, page="replies")
    )
    history = config_path(api).parent / "config-history/changes.jsonl"
    row = json.loads(history.read_bytes())
    if corruption == "extra_target":
        row["items"].append(row["items"][0])
    elif corruption == "wrong_owner":
        row["items"][0].update(target="plugin", id="core")
    elif corruption == "invalid_value":
        row["items"][0]["changes"][0].update(
            path="/model/config/variant", after=["fictional-secret"]
        )
    else:
        row["items"][0]["changes"][0]["before"] = "fictional-secret"
    history.write_text(json.dumps(row) + "\n", encoding="utf-8")
    stage = tmp_path / "stage"
    with pytest.raises(SourceError, match="opaque_configuration_history"):
        read_backup(api, stage)
    assert not (stage / history.relative_to(api.home)).exists()


def test_backup_keeps_legacy_relative_record_for_plugin_named_core(api, tmp_path):
    plugin(
        api.home,
        "core",
        config={
            "type": "object",
            "properties": {
                "model": {"type": "object", "properties": {"variant": {"type": "string"}}}
            },
        },
    )
    history = config_path(api).parent / "config-history/changes.jsonl"
    history.parent.mkdir()
    entry = dict(
        at="2026-01-01T00:00:00+00:00",
        actor="webui",
        plugin_id="core",
        plan_id="a" * 32,
        result="saved",
        changes=[
            dict(
                path="/model/variant",
                before=None,
                after="fictional",
                before_source=None,
                after_source="companion",
            )
        ],
    )
    history.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    assert read_backup(api, tmp_path / "stage") == [entry]
