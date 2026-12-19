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


def test_workflow_keeps_required_matrix_and_gates_only_post_scan_steps():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert workflow.get("on", workflow.get(True)) == {
        "pull_request": None,
        "push": {"branches": ["main"]},
    }
    job = workflow["jobs"]["offline"]
    assert job["name"] == "offline (${{ matrix.os }}, Python ${{ matrix.python }})"
    assert job["strategy"]["matrix"] == {
        "os": ["ubuntu-latest", "windows-latest"],
        "python": ["3.10"],
    }
    steps = job["steps"]
    scan = next(i for i, s in enumerate(steps) if s.get("name") == "Public content scan")
    assert all("if" not in s for s in steps[: scan + 1])
    specs = steps[scan + 1]
    assert specs["if"] == "steps.scope.outputs.scope == 'specs'"
    assert specs["run"].split() == ["uv", "run", "--no-sync", "pytest", *SPEC_READERS.values()]
    full_guard = "steps.scope.outputs.scope != 'docs' && steps.scope.outputs.scope != 'specs'"
    assert all(s.get("if") == full_guard for s in steps[scan + 2 :])
    offline = next(s for s in steps if s.get("id") == "offline_tests")
    assert "pytest -n auto --dist loadgroup" in offline["run"]
    assert "--durations=25" in offline["run"].split()
    assert offline["timeout-minutes"] == 45
    scope = next(s for s in steps if s.get("id") == "scope")
    assert "scope=full" in scope["run"]
    assert "--github" in scope["run"]
    assert '[[ "$result" == "docs" || "$result" == "specs" ]]' in scope["run"]


@pytest.mark.parametrize("assertion", ["pass", "assert False"], ids=["passed", "failed"])
def test_ci_timeout_reports_worker_threads_in_teardown(tmp_path, assertion):
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["offline"]
    step = next(s for s in job["steps"] if s.get("id") == "offline_tests")
    assert 0 < int(job["env"]["CLYTIE_CI_TEST_TIMEOUT"]) < step["timeout-minutes"] * 60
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
            "PYTEST_ADDOPTS": job["env"]["PYTEST_ADDOPTS"],
            "CLYTIE_CI_TEST_TIMEOUT": "1",
        },
        capture_output=True,
        timeout=PROCESS_WAIT_TIMEOUT,
    )
    assert result.returncode == 1, result.stdout
    assert b"in blocked_teardown" in result.stderr
    assert b"in background" in result.stderr
    assert b"worker 'gw0' crashed while running" in result.stdout
