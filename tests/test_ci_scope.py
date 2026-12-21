import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .process_timeouts import PROCESS_WAIT_TIMEOUT

ROOT = Path(__file__).resolve().parents[1]
SCOPE = runpy.run_path(str(ROOT / "scripts/ci_scope.py"))
SPEC_READERS = {
    "docs/architecture/agent-spec.md": "tests/test_agent_relationship.py",
    "docs/architecture/speech-style-spec.md": "tests/test_speech_style.py",
}


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["README.md", "AGENTS.md", "docs/design/topic.md"], "docs"),
        (["docs/image.svg", "docs/nested/schema.json"], "docs"),
        (["docs/architecture/agent-spec.md"], "specs"),
        (["docs/architecture/speech-style-spec.md"], "specs"),
        (["AGENTS.md", *SPEC_READERS, "docs/roadmap.md"], "specs"),
        (["src/clytie/main.py", *SPEC_READERS], "full"),
        ([*SPEC_READERS, "tests/test_ci_scope.py"], "full"),
        ([*SPEC_READERS, ".github/workflows/ci.yml"], "full"),
        ([*SPEC_READERS, "docs/../app.py"], "full"),
        (["docs/architecture/AGENT-spec.md"], "full"),
        (["docs/bad\\nname.md"], "full"),
        (["README.md", "src/clytie/main.py"], "full"),
        (["plugins/example/README.md"], "full"),
        ([], "full"),
        ([".github/workflows/ci.yml"], "full"),
        (["tests/README.md"], "full"),
        (["scripts/example.md"], "full"),
        (["schemas/example.md"], "full"),
        (["examples/README.md"], "full"),
        (["uv.lock"], "full"),
        (["pyproject.toml"], "full"),
        (["docs/../src/code.py"], "full"),
        (["/docs/topic.md"], "full"),
        (["docs\\topic.md"], "full"),
        (["docs/"], "full"),
        ([None], "full"),
        ("README.md", "full"),
    ],
)
def test_classify_changed_files(files, expected):
    assert SCOPE["classify_files"](files) == expected


def test_all_document_readers_are_covered_by_spec_checks():
    assert SCOPE["TEST_DOCUMENTS"] == SPEC_READERS.keys()
    documents = sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / "docs").rglob("*") if path.is_file()
    )
    test_roots = [ROOT / "tests", *sorted((ROOT / "plugins").glob("*/tests"))]
    missing = []
    for test_root in test_roots:
        for source in sorted(test_root.rglob("*.py")):
            # This module uses document paths as classification inputs only.
            if source == Path(__file__).resolve():
                continue
            reader = source.relative_to(ROOT).as_posix()
            for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
                for document in documents:
                    if document in line and SPEC_READERS.get(document) != reader:
                        missing.append(
                            f"{document}: {source.relative_to(ROOT).as_posix()}:{line_number}"
                        )
    assert not missing, (
        "Register document readers and include them in the spec checks:\n" + "\n".join(missing)
    )


def test_cli_file_list_and_invalid_input():
    for value, expected in [
        (' ["docs/topic.md"] ', "docs"),
        (json.dumps(list(SPEC_READERS)), "specs"),
        ("invalid", "full"),
    ]:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_scope.py")],
            input=value,
            text=True,
            capture_output=True,
            check=True,
        )
        assert result.stdout.strip() == expected


@pytest.mark.parametrize("event_name", ["pull_request", "push"])
def test_github_compare_uses_event_range_and_checks_both_rename_paths(tmp_path, event_name):
    github_scope = SCOPE["github_scope"]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path).decode().strip()

    git("init", "-q")
    git("config", "user.name", "Fictional Test")
    git("config", "user.email", "test@example.com")
    (tmp_path / "code.py").write_text("fictional\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "README.md").write_text("fictional docs\n")
    git("add", ".")
    git("commit", "-qm", "docs")
    head = git("rev-parse", "HEAD")
    event = tmp_path / "event.json"

    def scope(start=base, end=head):
        payload = (
            {"pull_request": {"base": {"sha": start}, "head": {"sha": end}}}
            if event_name == "pull_request"
            else {"before": start, "after": end}
        )
        event.write_text(json.dumps(payload))
        return github_scope(event_name, event, tmp_path)

    assert scope() == "docs"
    assert github_scope("unknown", event, tmp_path) == "full"
    assert scope(start="f" * 40) == "full"
    assert scope(start="0" * 40) == "full"
    assert scope(end=base) == "full"
    assert scope(start="--help") == "full"
    assert github_scope(event_name, tmp_path / "absent", tmp_path) == "full"
    event.write_text("{}")
    assert github_scope(event_name, event, tmp_path) == "full"
    for document in SPEC_READERS:
        path = tmp_path / document
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fictional specification")
    git("add", "docs")
    git("commit", "-qm", "add specifications")
    specs = git("rev-parse", "HEAD")
    assert scope(end=specs) == "specs"
    git("mv", "docs/architecture/agent-spec.md", "docs/renamed.md")
    git("commit", "-qm", "move a required specification")
    assert scope(start=specs, end=git("rev-parse", "HEAD")) == "full"
    git("checkout", "-q", "--detach", specs)
    git("rm", "-q", "docs/architecture/speech-style-spec.md")
    git("commit", "-qm", "delete a required specification")
    assert scope(start=specs, end=git("rev-parse", "HEAD")) == "full"
    git("checkout", "-q", "--detach", head)
    git("mv", "code.py", "code.md")
    git("commit", "-qm", "rename code into documentation")
    renamed = git("rev-parse", "HEAD")
    assert scope(end=renamed) == "full"
    (tmp_path / "README.md").write_text("updated docs\n")
    git("commit", "-qam", "update docs after rename")
    tip = git("rev-parse", "HEAD")
    assert scope(start=renamed, end=tip) == "docs"
    assert scope(start=head, end=tip) == "full"

    # Diverging histories: restoring code from the old tip counts for a push.
    git("checkout", "-q", "--detach", head)
    (tmp_path / "README.md").write_text("other docs\n")
    git("commit", "-qam", "update docs from common ancestor")
    expected = "full" if event_name == "push" else "docs"
    assert scope(start=tip, end=git("rev-parse", "HEAD")) == expected


def workflow():
    import yaml

    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())


def test_workflow_keeps_required_names_and_gates_only_post_scan_steps():
    ci = workflow()
    assert ci.get("on", ci.get(True)) == {
        "pull_request": None,
        "push": {"branches": ["main"]},
    }
    jobs = ci["jobs"]
    for platform in ("windows", "ubuntu"):
        assert jobs[platform]["name"] == f"offline ({platform}-latest, Python 3.10)"
        assert jobs[platform]["runs-on"] == "ubuntu-latest"
    scope = jobs["scope"]
    assert scope["outputs"]["scope"] == "${{ steps.scope.outputs.scope }}"
    checkout, python, classify = scope["steps"]
    assert checkout["with"]["fetch-depth"] == 0
    assert python["with"]["python-version"] == "3.10"
    assert classify["id"] == "scope"
    assert "scope=full" in classify["run"]
    assert "--github" in classify["run"]
    assert '[[ "$result" == "docs" || "$result" == "specs" ]]' in classify["run"]

    steps = jobs["ubuntu_1"]["steps"]
    assert steps == jobs["windows_1"]["steps"]
    assert "needs.scope.result != 'success'" in steps[0]["if"]
    assert steps[1:3] == [checkout, python]
    install, scan, specs = steps[3:6]
    assert "uv sync --locked" in install["run"]
    assert "check-public-files --all-files" in scan["run"]
    assert all("if" not in s for s in steps[1:5])
    assert specs["if"] == "needs.scope.outputs.scope == 'specs'"
    assert specs["run"].split() == ["uv", "run", "--no-sync", "pytest", *SPEC_READERS.values()]
    assert [s["name"] for s in steps[6:]] == [
        "Ruff",
        "Format",
        "SDK boundary and clock checks",
        "Official plugin catalog",
        "Supervisor subprocess smoke",
        "API and management subprocess smoke",
        "Offline tests",
        "Validate fictional home",
        "Build wheel and source distribution",
    ]
    assert all(s["if"] == "needs.scope.outputs.scope == 'full'" for s in steps[6:])


def test_shards_have_unique_receipts_and_keep_full_suite_protections():
    for platform, count in (("ubuntu", 2), ("windows", 3)):
        _check_shard_steps(platform, count)


def _check_shard_steps(platform, count):
    ci = workflow()
    jobs = ci["jobs"]
    primary = jobs[f"{platform}_1"]["steps"]
    offline = next(s for s in primary if s.get("id") == "offline_tests")
    assert "pytest -n auto --dist loadgroup" in offline["run"]
    assert "--durations=25" in offline["run"].split()
    assert "-p tests.ci_shards --ci-shard=${{ env.SHARD }}" in offline["run"]
    assert "--ci-shard-count=${{ runner.os == 'Windows' && 3 || 2 }}" in offline["run"]
    assert offline["timeout-minutes"] == "${{ runner.os == 'Windows' && 60 || 45 }}"
    assert "github.job" in offline["env"]["CLYTIE_BENCHMARK_RUNNER_ID"]
    assert ci["env"]["PYTEST_ADDOPTS"] == "-p no:faulthandler --max-worker-restart=0"
    for i in range(1, count + 1):
        shard = jobs[f"{platform}_{i}"]
        assert shard["runs-on"] == f"{platform}-latest"
        assert shard["needs"] == "scope"
        assert shard["env"]["SHARD"] == str(i)
        assert (
            shard["outputs"]["plan"]
            == "${{ steps.offline_tests.outputs.plan_" + f"{i}_of_{count}" + " }}"
        )
        if i == 1:
            assert "if" not in shard
        else:
            assert shard["if"] == "needs.scope.outputs.scope == 'full'"
            assert shard["steps"] == [*primary[1:4], offline]


def test_gate_rejects_missing_failed_and_disagreeing_shards(monkeypatch):
    for platform, count in (("ubuntu", 2), ("windows", 3)):
        with monkeypatch.context() as env:
            _check_gate(env, platform, count)


def _check_gate(monkeypatch, platform, count):
    gate = workflow()["jobs"][platform]
    assert gate["if"] == "always()"
    assert gate["needs"] == ["scope", *(f"{platform}_{i}" for i in range(1, count + 1))]
    (step,) = gate["steps"]
    assert step["shell"] == "python"
    assert step["env"]["RESULTS"] == "${{ toJSON(needs) }}"
    monkeypatch.setenv("GITHUB_JOB", platform)

    def check(scope, results, plans, scope_result="success"):
        needs = {"scope": {"result": scope_result, "outputs": {"scope": scope}}}
        for i, (result, plan) in enumerate(zip(results, plans, strict=True), 1):
            needs[f"{platform}_{i}"] = {"result": result, "outputs": {"plan": plan} if plan else {}}
        monkeypatch.setenv("RESULTS", json.dumps(needs))
        exec(step["run"], {})

    passed = ["success"] * count
    plans = ["same"] * count
    quick = ["success"] + ["skipped"] * (count - 1)
    check("full", passed, plans)
    for scope in ("docs", "specs"):
        check(scope, quick, [None] * count)
        with pytest.raises(SystemExit):
            check(scope, ["failure", *quick[1:]], plans)
        with pytest.raises(SystemExit):
            check(scope, passed, plans)
    for i in range(count):
        for invalid in ("cancelled", "skipped", "failure"):
            with pytest.raises(SystemExit):
                check("full", [invalid if j == i else "success" for j in range(count)], plans)
        for invalid in (None, "different"):
            with pytest.raises(SystemExit):
                check("full", passed, [invalid if j == i else "same" for j in range(count)])
    with pytest.raises(SystemExit):
        check("full", passed, [None] * count)
    with pytest.raises(SystemExit):
        check("unknown", passed, plans)
    with pytest.raises(SystemExit):
        check("full", passed, plans, "failure")


@pytest.mark.parametrize("assertion", ["pass", "assert False"], ids=["passed", "failed"])
def test_ci_timeout_reports_worker_threads_in_teardown(tmp_path, assertion):
    ci = workflow()
    assert ci["env"]["CLYTIE_CI_TEST_TIMEOUT"] == "300"
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_stuck.py").write_text(
        "import threading\n"
        "import pytest\n"
        "def background():\n"
        "    threading.Event().wait()\n"
        "@pytest.fixture\n"
        "def blocked_teardown():\n"
        "    threading.Thread(target=background, daemon=True).start()\n"
        "    yield\n"
        "    threading.Event().wait(6)\n"
        "def test_stuck(blocked_teardown):\n"
        f"    {assertion}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-n1", "--dist", "loadgroup", "-v", "test_stuck.py"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTEST_ADDOPTS": ci["env"]["PYTEST_ADDOPTS"],
            "CLYTIE_CI_TEST_TIMEOUT": "1",
        },
        capture_output=True,
        timeout=PROCESS_WAIT_TIMEOUT,
    )
    assert result.returncode == 1, result.stdout
    assert b"in blocked_teardown" in result.stderr
    assert b"in background" in result.stderr
    assert b"worker 'gw0' crashed while running" in result.stdout
