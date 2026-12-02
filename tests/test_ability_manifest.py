"""B14 清单契约通过离线宿主与实例配置的入口校验。"""

import json

import pytest

from clytie.config import load_home
from clytie.plugin_host.manifests import ManifestError, read_manifest

from .test_config import ROOT, make_home
from .test_host_discovery import make_manifest

ABILITY = {"name": "回显", "text": "重复给出的文字"}


def write_ability_manifest(tmp_path, level, ability, sdk=">=0.28,<1.0", category="tool"):
    fields = {}
    if level == "plugin":
        fields["ability"] = ability
    else:
        echo = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_text(encoding="utf-8"))
        fields["contributes"] = echo["contributes"]
        fields["contributes"]["tools"][0]["ability"] = ability
    return make_manifest(
        tmp_path, "sample-tool", category=category, requires={"sdk": sdk}, **fields
    )


@pytest.mark.parametrize("level", ["tool", "plugin"])
@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("name", ""),
        ("name", "字" * 13),
        ("name", "两\n行"),
        ("text", ""),
        ("text", "字" * 61),
        ("text", "两\r行"),
        ("text", "查看 core_view"),
        ("note", ""),
        ("note", "字" * 31),
        ("note", "两\u2028行"),
        ("note", "用 core_tool"),
    ],
)
def test_ability_rejects_invalid_words(tmp_path, level, field, invalid):
    path = write_ability_manifest(tmp_path, level, {**ABILITY, field: invalid})
    with pytest.raises(ManifestError) as error:
        read_manifest(path, repo_root=ROOT)
    assert any(issue.pointer.endswith("/ability/" + field) for issue in error.value.issues)


@pytest.mark.parametrize(
    ("level", "category", "changes"),
    [
        ("tool", "tool", {"audience": ["owner"]}),
        ("plugin", "model", {}),
        ("plugin", "channel", {}),
        ("plugin", "tool", {"audience": []}),
        ("plugin", "behavior", {"audience": ["other"]}),
        ("plugin", "behavior", {"public": True}),
        ("tool", "tool", {"public": True}),
    ],
)
def test_ability_rejects_wrong_category_audience_and_public(tmp_path, level, category, changes):
    path = write_ability_manifest(tmp_path, level, {**ABILITY, **changes}, category=category)
    with pytest.raises(ManifestError):
        read_manifest(path, repo_root=ROOT)


@pytest.mark.parametrize("level", ["tool", "plugin"])
@pytest.mark.parametrize("sdk", [">=0.27.1,<1", "<1", ">=0.28rc1,<1"])
def test_ability_rejects_sdk_range_allowing_earlier_versions(tmp_path, level, sdk):
    path = write_ability_manifest(tmp_path, level, ABILITY, sdk=sdk)
    with pytest.raises(ManifestError, match="/requires/sdk"):
        read_manifest(path, repo_root=ROOT)


@pytest.mark.parametrize(
    ("level", "category", "ability"),
    [
        ("tool", "tool", {"name": "字" * 12, "text": "字" * 60, "note": "字" * 30}),
        ("plugin", "tool", ABILITY),
        ("plugin", "behavior", {**ABILITY, "audience": ["owner", "peer", "member", "stranger"]}),
    ],
)
def test_ability_accepts_limits_and_optional_audience(tmp_path, level, category, ability):
    path = write_ability_manifest(tmp_path, level, ability, sdk="~=0.28", category=category)
    assert read_manifest(path, repo_root=ROOT).id == "sample-tool"


def test_old_manifest_without_ability_still_accepted(tmp_path):
    path = make_manifest(tmp_path, "sample-tool", requires={"sdk": ">=0.7,<1.0"})
    assert "ability" not in read_manifest(path, repo_root=ROOT).data


def test_configuration_reports_ability_sdk_floor_at_manifest(tmp_path):
    home, root, _, _ = make_home(tmp_path)
    path = root / "plugins/fake-model/plugin.json"
    data = json.loads(path.read_bytes())
    data.update(category="behavior", ability=ABILITY, requires={"sdk": ">=0.27,<1"})
    path.write_text(json.dumps(data), encoding="utf-8")
    report = load_home(home, repo_root=root)
    assert any(
        issue.file == str(path) and issue.pointer == "/requires/sdk" for issue in report.errors
    )
