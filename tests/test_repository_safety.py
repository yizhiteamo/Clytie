"""Exercise the actual hook program without writing sensitive-looking fixtures."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
PROGRAM = shlex.split(CONFIG["repos"][0]["hooks"][0]["entry"])[2]


def run_scan(
    monkeypatch,
    capsys,
    content="safe",
    *,
    private=False,
    denylist="private-example-token\n",
    filename="fixture.txt",
    size=None,
    message=False,
):
    def read_text(path, **kwargs):
        if path.name == "private-denylist.txt":
            if denylist is None:
                raise FileNotFoundError
            return denylist
        return content

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "is_file", lambda path: True)
    monkeypatch.setattr(Path, "is_symlink", lambda path: False)
    monkeypatch.setattr(
        Path,
        "stat",
        lambda path, **kwargs: SimpleNamespace(
            st_size=len(content.encode()) if size is None else size
        ),
    )
    scope = "private" if private else "public"
    stage = "commit-message" if message else "files"
    hook = next(h for h in CONFIG["repos"][0]["hooks"] if h["id"] == f"check-{scope}-{stage}")
    if private:
        monkeypatch.setattr(os, "environ", {"CLYTIE_HOME": "fixture"})
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, b"", b"")
        )
    monkeypatch.setattr(sys, "argv", ["scan", *hook.get("args", []), filename])
    with pytest.raises(SystemExit) as result:
        exec(compile(PROGRAM, "safety-hook", "exec"), {"__name__": "__main__"})
    return result.value.code, capsys.readouterr().out


@pytest.mark.parametrize("denylist", [None, "", "# only a comment\n"])
def test_private_list_is_required(monkeypatch, capsys, denylist):
    code, output = run_scan(monkeypatch, capsys, private=True, denylist=denylist)
    assert code == 1
    assert "private-scan-unavailable" in output


@pytest.mark.parametrize("message", [False, True])
def test_private_match_is_rejected_without_echo(monkeypatch, capsys, message):
    marker = "private-example-token"
    code, output = run_scan(monkeypatch, capsys, marker.upper(), private=True, message=message)
    assert code == 1
    assert "private-content" in output
    assert marker not in output.lower()


def test_hook_options_end_before_filenames(monkeypatch, capsys):
    # A file named like a CLI option must still be scanned by each configured hook.
    for hook in CONFIG["repos"][0]["hooks"]:
        private = "private" in hook["id"]
        marker = "private-example-token" if private else "person" + "@" + "mail" + ".org"
        code, output = run_scan(
            monkeypatch,
            capsys,
            marker,
            private=private,
            message="commit-msg" in hook["stages"],
            filename="--help",
        )
        assert code == 1, hook["id"]
        assert ("private-content" if private else "possible-personal-email") in output


@pytest.fixture
def isolated_git(short_tmp_path, monkeypatch):
    # Do not unset variables in the worker. Windows can lose empty values on restoration.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "CLYTIE_", "PRE_COMMIT_")) and key != "SKIP"
    }
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("PRE_COMMIT_HOME", str(short_tmp_path / "hooks"))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    repo = short_tmp_path / "main repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git("init")
    git("config", "user.name", "fixture")
    git("config", "user.email", "owner@example.invalid")
    return repo


def git(*args, success=True):
    result = subprocess.run(
        ["git", *args], env=os.environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60
    )
    assert (result.returncode == 0) == success, result.stdout
    return result.stdout


def test_contributor_commit_keeps_public_checks(isolated_git):
    shutil.copy(ROOT / ".pre-commit-config.yaml", isolated_git)
    subprocess.run(
        [sys.executable, "-m", "pre_commit", "install"], env=os.environ, check=True, timeout=30
    )
    marker = "person" + "@" + "mail" + ".org"
    file = isolated_git / "fixture.txt"
    (isolated_git / "--private").write_text("safe")
    file.write_text(marker)
    git("add", ".")
    assert b"possible-personal-email" in git("commit", "-m", "safe", success=False)
    file.write_text("safe")
    git("add", ".")
    assert b"possible-personal-email" in git("commit", "-m", marker, success=False)
    assert git("commit", "-m", "safe").count(b"private-scan-skipped") == 2


def test_history_uses_script_repository_from_another_directory(isolated_git):
    repo = isolated_git
    shutil.copy(ROOT / ".pre-commit-config.yaml", repo)
    scripts = repo / "scripts"
    scripts.mkdir()
    script = shutil.copy(ROOT / "scripts/audit_history.py", scripts)
    caller = repo.parent / "elsewhere" / "caller"
    caller.mkdir(parents=True)
    git("init", str(caller))
    (caller.parent / "Clytie-home").mkdir()

    def audit(success):
        result = subprocess.run(
            [sys.executable, script],
            cwd=caller,
            env={**os.environ, "GIT_DIR": str(caller / ".git")},
            capture_output=True,
            timeout=30,
        )
        assert not result.stderr
        assert (result.returncode == 0) == success, result.stdout
        return result.stdout

    git("commit", "--allow-empty", "-m", "fictional-marker")
    output = audit(True)
    assert b"public only" in output and b"1 commits" in output
    git("commit", "--allow-empty", "-m", "latest")
    shallow = caller / "shallow"
    shallow.write_bytes(git("rev-parse", "HEAD"))
    os.environ["GIT_SHALLOW_FILE"] = str(shallow)
    assert b"2 commits" in audit(True)
    home = repo.parent / "Clytie-home"
    home.mkdir()
    (home / "private-denylist.txt").write_text("fictional-marker")
    output = audit(False)
    assert b"private-content" in output and b"fictional-marker" not in output
    (home / "private-denylist.txt").write_text("unrelated")
    assert b"public and private" in audit(True)
    home.rename(repo.parent / "inactive")
    os.environ["CLYTIE_REQUIRE_PRIVATE_SCAN"] = "true"
    assert b"private-scan-unavailable" in audit(False)
    del os.environ["CLYTIE_REQUIRE_PRIVATE_SCAN"]
    git("commit", "--allow-empty", "-m", "person" + "@" + "mail" + ".org")
    assert b"possible-personal-email" in audit(False)
    git("config", "clytie.requirePrivateScan", "true")
    output = audit(False)
    assert b"private-scan-unavailable" in output and b"possible-personal-email" in output

    # An unreadable history must fail safely even when the private scan also failed.
    del os.environ["GIT_SHALLOW_FILE"]
    (repo / ".git" / "shallow").write_text("fictional-marker\n")
    output = audit(False)
    assert b"history-scan-unavailable" in output and b"fictional-marker" not in output
    assert str(repo).encode() not in output and b"Traceback" not in output


def scan_private(monkeypatch, capsys, expected):
    monkeypatch.setattr(sys, "argv", ["scan", "--private", "fixture.txt"])
    with pytest.raises(SystemExit) as result:
        exec(compile(PROGRAM, "safety-hook", "exec"), {"git_env": os.environ})
    captured = capsys.readouterr()
    assert not captured.err
    assert result.value.code == (expected not in {"executed", "skipped"}), captured.out
    assert expected in captured.out
    assert str(Path.cwd().parent) not in captured.out
    assert "fictional-marker" not in captured.out


def test_worktree_and_clone_detection(isolated_git, monkeypatch, capsys):
    repo = isolated_git
    (repo / "fixture.txt").write_text("fictional-marker")
    git("add", ".")
    git("commit", "-m", "fixture")
    linked = repo.parent / "other" / "linked"
    clone = repo.parent / "independent" / "clone"
    git("worktree", "add", "--detach", str(linked))
    git("config", "--local", "clytie.requirePrivateScan", "true")
    git("clone", "--local", str(repo), str(clone))
    monkeypatch.setenv("CLYTIE_REQUIRE_PRIVATE_SCAN", "OFF")
    monkeypatch.chdir(linked)
    scan_private(monkeypatch, capsys, "private-scan-unavailable")
    monkeypatch.chdir(clone)
    scan_private(monkeypatch, capsys, "skipped")
    monkeypatch.chdir(linked)
    git("config", "--local", "clytie.requirePrivateScan", "false")
    main_home = repo.parent / "Clytie-home"
    main_home.mkdir()
    (main_home / "private-denylist.txt").write_text("fictional-marker")
    scan_private(monkeypatch, capsys, "private-content")
    local_home = linked.parent / "Clytie-home"
    local_home.mkdir()
    (local_home / "private-denylist.txt").write_text("other")
    scan_private(monkeypatch, capsys, "CLYTIE_HOME")
    monkeypatch.setenv("CLYTIE_HOME", str(local_home))
    scan_private(monkeypatch, capsys, "executed")


def test_private_switches_and_invalid_sources(isolated_git, monkeypatch, capsys):
    (isolated_git / "fixture.txt").write_text("safe")
    git("config", "--local", "clytie.requirePrivateScan", "false")
    for value in ("YeS", "", "fictional-marker"):
        monkeypatch.setenv("CLYTIE_REQUIRE_PRIVATE_SCAN", value)
        scan_private(monkeypatch, capsys, "private-scan-unavailable")
    monkeypatch.delenv("CLYTIE_REQUIRE_PRIVATE_SCAN")
    home = isolated_git.parent / "Clytie-home"
    home.mkdir()
    terms = home / "private-denylist.txt"
    terms.write_bytes(b"\xff")
    scan_private(monkeypatch, capsys, "private-scan-unavailable")
    terms.write_text("other")
    monkeypatch.setenv("CLYTIE_REQUIRE_PRIVATE_SCAN", "YeS")
    scan_private(monkeypatch, capsys, "executed")
    monkeypatch.delenv("CLYTIE_REQUIRE_PRIVATE_SCAN")
    for value in (" ", "missing"):
        monkeypatch.setenv("CLYTIE_HOME", value)
        scan_private(monkeypatch, capsys, "private-scan-unavailable")
    monkeypatch.delenv("CLYTIE_HOME")
    git("config", "--local", "clytie.requirePrivateScan", "fictional-marker")
    scan_private(monkeypatch, capsys, "private-scan-unavailable")


def test_git_errors_cannot_mean_unset(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(os, "environ", {})
    for code, out, err in [(1, b"", b"warning"), (2, b"", b""), (0, b"true\0off\0", b"")]:
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, code, out, err)
        )
        scan_private(monkeypatch, capsys, "private-scan-unavailable")

    def incomplete(args, **kwargs):
        if args[1] == "config":
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return subprocess.CompletedProcess(args, 0, f"worktree {repo}\0HEAD \0".encode(), b"")

    monkeypatch.setattr(subprocess, "run", incomplete)
    scan_private(monkeypatch, capsys, "private-scan-unavailable")


@pytest.mark.parametrize(
    "content",
    [
        "account = " + "3" + "8" * 9,
        "person" + "@" + "mail" + ".org",
        "sk-" + "x" * 32,
        "api_" + 'key = os.environ.get("TEST_KEY", "unclassified-sensitive-default")',
    ],
)
def test_rejects_sensitive_patterns(monkeypatch, capsys, content):
    assert run_scan(monkeypatch, capsys, content)[0] == 1


@pytest.mark.parametrize(
    "filename",
    [
        "storage.db-wal",
        "storage.sqlite3",
        "record.png",
        "secrets/example.json",
        "data/example.json",
        "private-denylist.txt",
        "record.zip",
    ],
)
def test_forbidden_files(monkeypatch, capsys, filename):
    assert run_scan(monkeypatch, capsys, filename=filename)[0] == 1


def test_rejects_large_file(monkeypatch, capsys):
    assert run_scan(monkeypatch, capsys, size=1024 * 1024 + 1)[0] == 1


def test_accepts_documented_fictional_data_and_source(monkeypatch, capsys):
    content = "account: 1000000001\nowner@example.invalid\n20261028\nv0.1.0\n" + "a" * 64
    assert run_scan(monkeypatch, capsys, content, filename="src/clytie/memory/core.py")[0] == 0


@pytest.mark.parametrize("suffix", ["", "a", "F", "abc" * 11])
def test_short_hex_hash_with_letters_is_not_account_number(monkeypatch, capsys, suffix):
    value = "c" + "1" * 6 + suffix
    assert run_scan(monkeypatch, capsys, "commit `" + value + "`")[0] == 0


@pytest.mark.parametrize("value", ["1" * 7, "c" + "1" * 5, "c" + "1" * 40, "g" + "1" * 7])
def test_hash_exception_does_not_hide_plain_or_non_hash_numbers(monkeypatch, capsys, value):
    assert run_scan(monkeypatch, capsys, value)[0] == 1


def test_short_hash_still_checked_by_private_list(monkeypatch, capsys):
    value = "c" + "1" * 6
    assert run_scan(monkeypatch, capsys, value, private=True, denylist=value)[0] == 1


def test_lock_metadata_has_narrow_allowance(monkeypatch, capsys):
    content = (
        'sdist = { url = "https://files.pythonhosted.org/packages/aa/bb/'
        + "c" * 60
        + '/example-1.0.0.tar.gz", hash = "sha256:'
        + "d" * 64
        + '", size = '
        + str(1024 * 1024 + 3)
        + ', upload-time = "2026-01-01T00:00:00.123Z" }'
    )
    assert run_scan(monkeypatch, capsys, content, filename="uv.lock")[0] == 0


def test_lock_file_is_not_exempt_from_account_scan(monkeypatch, capsys):
    assert run_scan(monkeypatch, capsys, "account = " + "8" * 9, filename="uv.lock")[0] == 1


def test_schema_secret_object_opening_contains_no_credential(monkeypatch, capsys):
    key = "sec" + "ret"
    declaration = f'"{key}": {{'
    assert run_scan(monkeypatch, capsys, declaration)[0] == 0
    assert run_scan(monkeypatch, capsys, declaration, private=True, denylist=key)[0] == 1


@pytest.mark.parametrize("value", ['"unapproved-fictional-value"', '{"value": "unapproved"}'])
def test_schema_structure_exception_does_not_allow_values(monkeypatch, capsys, value):
    key = "sec" + "ret"
    assert run_scan(monkeypatch, capsys, f'"{key}": {value}')[0] == 1
