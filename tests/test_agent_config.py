"""A3.2 配置范围与跨字段约束；只用临时虚构实例。"""

import pytest

from clytie.config import load_home

from .test_config import make_home, write_yaml


@pytest.mark.parametrize(
    "field,value",
    [
        ("agent.max_tool_rounds", 0),
        ("agent.max_tool_rounds", 9),
        ("agent.model_call_seconds", 9),
        ("agent.model_call_seconds", 601),
        ("replies.fallback_private", "x" * 201),
        ("replies.network_wait_private", "x" * 201),
        ("replies.source", "other"),
        ("model_outage.retry_window_seconds", 301),
        ("model_outage.retry_backoff_seconds", [0]),
        ("model_outage.recheck_minutes", []),
        ("model_outage.private_hours", 73),
        ("tasks.cancel_words", []),
        ("tasks.cancel_words", ["x" * 11]),
        ("boundary.pause_hours", 0),
        ("boundary.input_filter.words", ["x" * 101]),
        ("boundary.input_filter.patterns", ["["]),
        ("boundary.input_filter.patterns", ["x" * 201]),
        ("outbound.style_words", ["x" * 51]),
        ("protection.enter_ratio", 0.4),
        ("protection.exit_ratio", 0.2),
        ("names.internal_scenes", ["public_group"]),
        ("names.internal_scenes", []),
    ],
)
def test_agent_config_reports_file_and_field(tmp_path, field, value):
    home, repo, _, companion = make_home(tmp_path)
    parts = field.split(".")
    target = companion
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert not report.valid
    assert any(e.file.endswith("companion.yaml") for e in report.errors)
    pointer = "/" + field.replace(".", "/")
    if field == "protection.enter_ratio":
        pointer = "/protection/exit_ratio"
    assert any(e.pointer.startswith(pointer) for e in report.errors) or (
        field == "names.internal_scenes"
        and any(e.pointer.startswith("/memory/private_scenes") for e in report.errors)
    )


def test_agent_config_accepts_empty_fallback_and_distinct_ratios(tmp_path):
    home, repo, _, companion = make_home(tmp_path)
    companion["replies"] = {"fallback_private": ""}
    companion["protection"] = {"enter_ratio": 0, "exit_ratio": 1}
    companion["boundary"] = {"input_filter": {"patterns": ["fictional.*"]}}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert report.valid, report.to_dict()
    config = report.plugin_configs["companion_a"]["config"]
    assert config["replies"]["source"] == "custom" and config["replies"]["fallback_private"] == ""
    assert list(config["model_outage"]["retry_backoff_seconds"]) == [5, 15]
    assert list(config["model_outage"]["recheck_minutes"]) == [1, 2, 4, 8, 15]


@pytest.mark.parametrize("pattern", [r"^\S+$", r"spam\Z", "SPAM"])
def test_filter_patterns_validate_with_runtime_compiler(tmp_path, pattern):
    home, repo, _, companion = make_home(tmp_path)
    companion["boundary"] = {"input_filter": {"patterns": [pattern]}}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert report.valid, report.to_dict()


def test_reserved_core_tool_name_rejected_by_manifest_schema():
    import json
    from pathlib import Path

    from jsonschema import Draft202012Validator

    root = Path(__file__).resolve().parents[1]
    schema = json.loads((root / "schemas/plugin.schema.json").read_text(encoding="utf-8"))
    manifest = json.loads((root / "plugins/echo-tool/plugin.json").read_text(encoding="utf-8"))
    manifest["contributes"]["tools"][0]["name"] = "core_fictional"
    errors = list(Draft202012Validator(schema).iter_errors(manifest))
    assert any(list(e.absolute_path)[-1] == "name" for e in errors)


@pytest.mark.parametrize(
    "code",
    ["boundary_notifier_unavailable", "boundary_notification_failed", "task_card_private_name"],
)
def test_status_exposes_each_dialogue_warning(tmp_path, code):
    import json

    from clytie.api import local_status

    home, repo, _, _ = make_home(tmp_path)
    state = home / "companions/companion_a/boundary/state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"warnings": [code, "fictional_unknown_code"], "actors": {}, "records": []}),
        encoding="utf-8",
    )
    report = local_status(home, repo_root=repo)
    assert report.valid
    expected = {"companion_id": "companion_a", "code": code}
    assert report.dialogue_notices == (expected,)
    assert report.to_dict()["dialogue_notices"] == [expected]
