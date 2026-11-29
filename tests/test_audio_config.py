import pytest

from clytie.config import load_home

from .test_config import make_home, write_yaml
from .test_host_discovery import make_manifest


def test_audio_defaults_without_plugin(tmp_path):
    home, repo, _, _ = make_home(tmp_path)
    report = load_home(home, repo_root=repo)
    assert report.valid
    audio = report.plugin_configs["companion_a"]["config"]["audio"]
    assert audio == {
        "transcriber": None,
        "language": None,
        "max_seconds": 60,
        "max_bytes": 10 * 1024 * 1024,
        "timeout_s": 20,
        "hints": (),
    }
    assert type(audio["max_bytes"]) is int


@pytest.mark.parametrize("setting", ["enabled", "disabled", "unlisted", "wrong_point", "missing"])
def test_audio_requires_enabled_transcriber(tmp_path, setting):
    home, repo, _, companion = make_home(tmp_path)
    pid = "sample-transcriber"
    if setting != "missing":
        make_manifest(
            repo / "plugins",
            pid,
            contributes={}
            if setting == "wrong_point"
            else {"transcriber": {"factory": "create_transcriber"}},
        )
    if setting != "unlisted":
        companion["plugins"][pid] = {"enabled": setting != "disabled", "config": {}}
    companion["audio"] = {"transcriber": pid, "language": "zh"}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert report.valid == (setting == "enabled"), report.errors
    if report.valid:
        assert report.plugin_configs["companion_a"]["config"]["audio"]["language"] == "zh"
    else:
        assert any(error.pointer == "/audio/transcriber" for error in report.errors)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_seconds", 4),
        ("max_seconds", 601),
        ("timeout_s", 4),
        ("timeout_s", 121),
        ("max_bytes", 0),
        ("max_bytes", 50 * 1024 * 1024 + 1),
        ("language", ""),
    ],
)
def test_audio_limits_identify_invalid_field(tmp_path, field, value):
    home, repo, _, companion = make_home(tmp_path)
    companion["audio"] = {field: value}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert any(error.pointer == f"/audio/{field}" for error in report.errors)


@pytest.mark.parametrize(
    ("extra", "valid"),
    [
        (["A" * 32] * 21, True),
        (["A" * 33], False),
        ([str(i) for i in range(20)], False),
        ([str(i) for i in range(19)], True),
        ([str(i) * 32 for i in range(6)] + ["q" * 7], True),
        ([str(i) * 32 for i in range(6)] + ["q" * 8], False),
    ],
)
def test_audio_hint_limits_apply_after_combining_and_deduplicating(tmp_path, extra, valid):
    home, repo, _, companion = make_home(tmp_path)
    companion["names"]["internal"] = "X"
    companion["names"]["external"] = {"public_group": " x "}
    companion["audio"] = {"hints": extra}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert report.valid == valid
    assert any(e.pointer == "/audio/hints" for e in report.errors) == (not valid)
