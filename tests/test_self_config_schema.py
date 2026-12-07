"""B20 的清单、授权范围和离线配置检查。"""

import pytest
import yaml

from clytie.config import freeze, load_home
from clytie.plugin_host.manifests import ManifestError, discover, read_manifest

from .test_config import ROOT, make_home, write_yaml
from .test_host_discovery import make_manifest

MARK = {"x-companion": {"adjustable": True}}
NUMBER = {"type": "integer", "minimum": 0, "maximum": 5}
ARRAY = {"type": "array", "minItems": 2, "maxItems": 2, "items": NUMBER}
TIME = {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}
ENUM = {"type": "string", "enum": ["low", "medium", "high"]}
BOOLEAN = {"type": "boolean"}
SCHEMA = {
    "type": "object",
    "properties": {
        "group": {
            **MARK,
            "type": "object",
            "properties": {
                "start": TIME,
                "a~/b": {**ARRAY, "x-ui": {"label": "次数"}},
                "enabled": BOOLEAN,
                "choice": ENUM,
                "size": NUMBER,
                "weight": {"type": "number", "minimum": 0, "maximum": 1},
                "text": {"type": "string"},
                "hidden": {**NUMBER, "x-ui": {"hidden": True}},
                "readonly": {**NUMBER, "x-ui": {"readonly": True}},
                "credential": ENUM,
            },
        },
        "other": NUMBER,
    },
    "default": {"x-companion": "ordinary data"},
}


@pytest.mark.parametrize(
    ("key", "node"),
    [
        ("text", {"type": "string"}),
        ("list", {"type": "array", "items": NUMBER}),
        ("list", {**ARRAY, "items": BOOLEAN}),
        ("list", {**ARRAY, "items": {**NUMBER, "x-ui": {"readonly": True}}}),
        ("mode", {**ENUM, "x-ui": {"readonly": True}}),
        ("mode", {**ENUM, "x-clytie-sensitive": True}),
        ("api_key_ref", ENUM),
        ("github_credential", ENUM),
        ("nested", {**NUMBER, "x-companion": {"adjustable": False}}),
    ],
)
def test_reject_unsafe_or_invalid_marker(tmp_path, key, node):
    schema = {"type": "object", "properties": {key: {**MARK, **node}}}
    path = make_manifest(tmp_path, "sample", config=schema)
    with pytest.raises(ManifestError, match=f"/config/properties/{key}/x-companion"):
        read_manifest(path, repo_root=ROOT)


@pytest.mark.parametrize("bounds", [{"minimum": 1}, {"maximum": 2}, {}])
@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("inherited", [False, True])
def test_adjustable_numbers_require_two_bounds(tmp_path, bounds, array, inherited):
    node = {"type": "number", **bounds}
    if array:
        node = {**ARRAY, "items": node}
    schema = {"type": "object", "properties": {"hours": node}}
    (schema if inherited else node).update(MARK)
    path = make_manifest(tmp_path, "sample", config=schema)
    with pytest.raises(ManifestError) as exc:
        read_manifest(path, repo_root=ROOT)
    issue = exc.value.issues[0]
    assert issue.pointer == "/config/properties/hours" + ("/items" if array else "")
    assert issue.expected == "可调整的数字必须有上下限"


def test_inherited_fields_are_public_leaves_only(tmp_path):
    from clytie.config.self_config import adjustable_fields

    path = make_manifest(tmp_path, "sample", config=SCHEMA)
    fields = adjustable_fields(read_manifest(path, repo_root=ROOT).data["config"])
    assert set(fields) == {
        "/group/" + key for key in ("start", "a~0~1b", "enabled", "choice", "size", "weight")
    }
    assert fields["/group/a~0~1b"] == {
        "kind": "array",
        "range": {"min": 0, "max": 5},
        "label": "group · 次数",
    }
    assert fields["/group/start"]["range"] == {"earliest": "00:00", "latest": "23:59"}
    assert fields["/group/choice"]["range"] == {"values": ENUM["enum"]}


def test_malformed_hint_reports_schema_error_instead_of_crashing_loader(tmp_path):
    home, repo, _, config = make_home(tmp_path)
    schema = {"type": "object", "properties": {"limit": {**NUMBER, **MARK, "x-ui": None}}}
    make_manifest(home / "plugins", "sample", config=schema)
    config["plugins"]["sample"] = {"enabled": True, "config": {}}
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    report = load_home(home, repo_root=repo)
    assert any(e.pointer == "/config/properties/limit/x-ui" for e in report.errors)


def test_invalid_annotations_cannot_open_fields():
    from clytie.config.self_config import adjustable_fields, in_range, validate_rule

    child = {**NUMBER, "x-companion": {"adjustable": False}}
    assert not adjustable_fields({"type": "object", "properties": {"limit": child}})
    assert not validate_rule({"type": "integer"}, {})
    assert not in_range({"type": "integer"}, {}, 1)


@pytest.mark.parametrize(
    ("node", "rule", "valid", "invalid"),
    [
        (NUMBER, {"min": 2}, 2, [1, 6, True, 2.5, "2"]),
        ({**NUMBER, "type": "number"}, {"max": 4}, 3.5, [float("inf"), float("nan"), True, 5]),
        (BOOLEAN, {"ask_first": True}, False, [1, "true", None]),
        (ARRAY, {"min": 2, "max": 4}, [4, 2], [[1, 3], [2, 5], [3], [3, True], "23"]),
        (ENUM, {"values": ["low"]}, "low", ["medium", "other", 0]),
        (TIME, {"earliest": "08:00"}, "08:00", ["07:59", "24:00", "9:00", "08:00\n"]),
        ({"type": "string", "x-ui": {"widget": "time"}}, {}, "23:59", ["23:60", "free"]),
    ],
)
def test_range_checks_both_schema_and_owner_rule(node, rule, valid, invalid):
    from clytie.config.self_config import in_range

    assert in_range(freeze(node), freeze(rule), valid)
    assert not any(in_range(node, rule, value) for value in invalid)


@pytest.mark.parametrize(
    ("key", "rule"),
    [
        ("other", {}),
        ("group/missing", {}),
        ("group", {}),
        ("group/readonly", {}),
        ("group/credential", {}),
        ("group/size", {"min": -1}),
        ("group/size", {"max": 6}),
        ("group/size", {"min": 3, "max": 2}),
        ("group/a~0~1b", {"min": -1}),
        ("group/choice", {"values": ["medium", "unknown"]}),
        ("group/choice", {"values": []}),
        ("group/start", {"earliest": "12:00", "latest": "02:00"}),
        ("group/start", {"latest": "24:00"}),
        ("group/enabled", {"values": ["yes"]}),
        ("group/enabled", {"ask_first": "yes"}),
    ],
)
def test_bad_allow_rule_points_to_escaped_path(tmp_path, key, rule):
    home, repo, _, config = make_home(tmp_path)
    make_manifest(home / "plugins", "sample", config=SCHEMA)
    config["plugins"]["sample"] = {"enabled": True, "config": {}}
    pointer = "/" + key
    config["self_config"] = {"allow": {"sample": {pointer: rule}}}
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    report = load_home(home, repo_root=repo)
    escaped = pointer.replace("~", "~0").replace("/", "~1")
    assert any(e.pointer.startswith(f"/self_config/allow/sample/{escaped}") for e in report.errors)


def test_unknown_disabled_and_bound_plugins_cannot_be_opened(tmp_path):
    home, repo, _, config = make_home(tmp_path)
    make_manifest(home / "plugins", "sample", config=SCHEMA)
    config["plugins"]["sample"] = {"enabled": False, "config": {}}
    plugins = ("sample", "missing", "fake-model", "fake-channel")
    config["self_config"] = {"allow": {pid: {"/group/size": {}} for pid in plugins}}
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    report = load_home(home, repo_root=repo)
    for pid in plugins:
        assert any(e.pointer.startswith(f"/self_config/allow/{pid}") for e in report.errors)


@pytest.mark.parametrize(
    ("key", "low", "high"),
    [
        ("own_idea_per_day", 0, 10),
        ("owner_asked_per_day", 1, 50),
        ("cooldown_days", 0, 365),
        ("owner_lock_days", 0, 365),
    ],
)
def test_self_config_limits_and_locations(tmp_path, key, low, high):
    home, repo, _, config = make_home(tmp_path)
    for value in (low, high, low - 1, high + 1, True, 1.5):
        config["self_config"] = {key: value}
        write_yaml(home / "companions/companion_a/companion.yaml", config)
        report = load_home(home, repo_root=repo)
        if type(value) is int and value in (low, high):
            assert report.valid, report.errors
        else:
            assert any(e.pointer == f"/self_config/{key}" for e in report.errors)


def test_official_habit_labels_and_start_times_in_prompt():
    from clytie.agent.self_config import section
    from clytie.config.self_config import adjustable_fields

    manifests = discover(ROOT / "plugins", repo_root=ROOT)
    starts = []
    for pid in ("social-feed", "proactive-chat", "chat-timing"):
        fields = adjustable_fields(manifests[pid].data["config"])
        assert len({field["label"] for field in fields.values()}) == len(fields), pid
        for path, field in fields.items():
            if path.endswith("/from"):
                starts.append(dict(field, value="01:00", ask_first=False, can_adjust=True))
    prompt = section({"items": starts, "remaining": 1})
    assert set(prompt.splitlines()[1:-1]) == {
        f"{name} · 开始时间：01:00（00:00–23:59）"
        for name in ("活跃时段", "她的休息时间 · 工作日", "她的休息时间 · 休息日")
    }


def test_defaults_and_official_openings(tmp_path):
    from clytie.config.self_config import adjustable_fields, limits

    assert limits({}) == {
        "own_idea_per_day": 1,
        "owner_asked_per_day": 10,
        "cooldown_days": 3,
        "owner_lock_days": 7,
    }
    assert limits({"cooldown_days": 0})["cooldown_days"] == 0
    expected = {
        "social-feed": {
            "/comic_days_per_week",
            "/min_daily",
            "/chances_per_day",
            "/active_hours/from",
            "/active_hours/to",
        },
        "proactive-chat": {
            "/silence_hours",
            "/morning_jitter_minutes",
            "/companion_rest/workday/from",
            "/companion_rest/workday/to",
            "/companion_rest/restday/from",
            "/companion_rest/restday/to",
        },
        "chat-timing": {"/activity"},
    }
    for pid, manifest in discover(ROOT / "plugins", repo_root=ROOT).items():
        assert set(adjustable_fields(manifest.data["config"])) == expected.get(pid, set()), pid
    home, _, _, config = make_home(tmp_path)
    example = ROOT / "examples/home/companions/companion_a/self-config.example.yaml"
    fragment = yaml.safe_load(example.read_text(encoding="utf-8"))
    config["plugins"].update(fragment["plugins"])
    config["self_config"] = fragment["self_config"]
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    report = load_home(home, repo_root=ROOT)
    assert report.valid, report.errors
