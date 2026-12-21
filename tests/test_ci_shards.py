"""Coverage contracts for the sharded offline suites."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from .ci_shards import allocate, digest, verified_plan
from .process_timeouts import PROCESS_WAIT_TIMEOUT


def test_files_and_transitive_groups_are_indivisible():
    rows = [
        ("a::first", ("ports",)),
        ("a::second", ()),
        ("b::first", ("ports",)),
        ("b::second", ("timed",)),
        ("c::first", ("timed",)),
        ("d::first", ()),
        ("e::first", ()),
        ("f::first", ()),
    ]
    for count in (2, 3):
        plan = allocate(rows, count)
        assert len(plan) == count
        assert plan == allocate(reversed(rows), count)
        assert sorted(key for part in plan for key in part) == sorted(key for key, _ in rows)
        assert all(plan)
        assert any(set(key for key, _ in rows[:5]) <= set(part) for part in plan)


def test_only_windows_reserves_capacity_for_smokes_and_checks():
    rows = [(f"file{n:03}::{i}", ()) for n in range(60) for i in range(100)]
    sizes = [len(part) for part in allocate(rows)]
    assert sorted(sizes) == [1700, 2100, 2200]
    assert sizes[0] == 1700
    assert [len(part) for part in allocate(rows, 2)] == [3000, 3000]


def test_empty_shards_and_duplicate_ids_fail_closed():
    for count in (2, 3):
        with pytest.raises(pytest.UsageError, match="empty"):
            allocate([("a::first", ())], count)
        with pytest.raises(pytest.UsageError, match="duplicate"):
            allocate([(f"{name}::first", ()) for name in "abca"], count)


def test_workers_must_agree_and_every_selected_test_must_run_once():
    selected = ["a", "b"]
    receipt = ("plan", digest(selected))
    assert verified_plan([receipt, receipt], ["b", "a"]) == "plan"
    assert not verified_plan([], selected)
    assert not verified_plan([receipt, None], selected)
    assert not verified_plan([receipt, ("different", receipt[1])], selected)
    for invalid in (["a"], ["a", "a"], [*selected, "b"], [*selected, "c"]):
        assert not verified_plan([receipt], invalid)


def test_xdist_shards_cover_the_suite_exactly_once(tmp_path):
    for count in (2, 3):
        suite = tmp_path / f"suite_{count}"
        suite.mkdir()
        _check_xdist_shards(suite, count)


def _check_xdist_shards(tmp_path, count):
    root = Path(__file__).resolve().parents[1]
    for i in range(6):
        (tmp_path / f"test_file_{i}.py").write_text(
            "import pytest\n"
            + ("@pytest.mark.xdist_group(name='shared')\n" if i < 2 else "")
            + "def test_sample():\n"
            + ("    pytest.skip('fixture')\n" if i == 5 else "    pass\n"),
            encoding="utf-8",
        )
    output = tmp_path / "outputs"
    shards = range(1, count + 1)
    for shard in shards:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "tests.ci_shards",
                "-n",
                "2",
                "--dist",
                "loadgroup",
                f"--ci-shard={shard}",
                f"--ci-shard-count={count}",
                "-q",
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(root), "GITHUB_OUTPUT": str(output)},
            capture_output=True,
            text=True,
            timeout=PROCESS_WAIT_TIMEOUT,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    receipts = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert set(receipts) == {f"plan_{i}_of_{count}" for i in shards}
    assert len(set(receipts.values())) == 1
    ids = [f"test_file_{i}.py::test_sample" + ("@shared" if i < 2 else "") for i in range(6)]
    expected = allocate([(key, ("shared",) if i < 2 else ()) for i, key in enumerate(ids)], count)
    assert receipts[f"plan_1_of_{count}"] == digest(expected)
