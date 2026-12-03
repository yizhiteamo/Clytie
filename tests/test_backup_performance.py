import importlib.util
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


def benchmark():
    path = Path(__file__).resolve().parents[1] / "scripts/benchmark_backup.py"
    spec = importlib.util.spec_from_file_location("backup_benchmark", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_percentiles_preserve_tail_and_empty_is_explicit():
    module = benchmark()
    assert module.percentiles([1, 2, 3, 4, 100]) == {
        "count": 5,
        "p50": 3,
        "p95": 100,
        "p99": 100,
        "max": 100,
    }
    assert module.percentiles([]) is None


@pytest.mark.parametrize("exit_fails", [False, True])
def test_capture_hold_includes_real_exit_even_when_release_fails(monkeypatch, exit_fails):
    module = benchmark()
    now, holds, waits = [0.0], [], []
    monkeypatch.setattr(module, "perf_counter", lambda: now[0])

    @contextmanager
    def lock():
        now[0] = 0.01
        try:
            yield
        finally:
            now[0] = 0.30
            if exit_fails:
                raise OSError("fictional release failure")

    coordinator = SimpleNamespace(_lock=lock)
    try:
        with module.observe_capture_lock(coordinator, 0.0, holds, waits):
            now[0] = 0.02
    except OSError:
        assert exit_fails
    assert holds == [300.0]
    assert waits == [10.0]


async def test_measurement_thread_cancellation_waits_for_real_completion():
    import asyncio
    import threading

    module = benchmark()
    loop = asyncio.get_running_loop()
    entered = loop.create_future()
    release, finished = threading.Event(), threading.Event()

    def operation():
        loop.call_soon_threadsafe(entered.set_result, None)
        try:
            release.wait(5)
        finally:
            finished.set()

    task = asyncio.create_task(module.measurement_thread(operation))
    await entered
    task.cancel()
    checkpoint = loop.create_future()
    loop.call_soon(checkpoint.set_result, None)
    await checkpoint
    assert not task.done()
    assert not finished.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


async def test_final_resource_scan_and_sampler_join_never_run_on_loop(tmp_path, monkeypatch):
    import threading

    module = benchmark()
    main_thread = threading.get_ident()
    scan_threads, join_threads = [], []
    original_scan, original_join = module.tree_bytes, threading.Thread.join

    def scan(path):
        scan_threads.append(threading.get_ident())
        return original_scan(path)

    def join(thread, *args, **kwargs):
        if thread.name == "benchmark-resource-sampler":
            join_threads.append(threading.get_ident())
        return original_join(thread, *args, **kwargs)

    monkeypatch.setattr(module, "tree_bytes", scan)
    monkeypatch.setattr(threading.Thread, "join", join)
    result = await module.run_case(
        tmp_path / "case",
        "small_text",
        backup=False,
        requests=2,
        interval=0.01,
        scale_override=(2, 1, 16),
    )
    assert scan_threads and all(thread != main_thread for thread in scan_threads)
    assert join_threads and all(thread != main_thread for thread in join_threads)
    assert result["sampler_thread_alive_after_close"] is False
    assert {row["name"] for row in result["phases"]} == {
        "measurement_final_disk_scan",
        "measurement_sampler_exit",
    }
    assert all(row["start_s"] >= result["samples"][-1]["end_s"] for row in result["phases"])


def adverse_result():
    return {
        "scale": "many_small_files",
        "scale_parameters": (128, 2048, 1024),
        "with_backup": True,
        "requests": 800,
        "interval_seconds": 0.025,
        "response_ms": {"count": 800, "p50": 1, "p95": 20, "p99": 100, "max": 500},
        "write_wait_ms": None,
        "samples_during_backup": 796,
        "overlap_response_ms": None,
        "backup": {
            "seconds": 98 + 7144 / 10**4,
            "completeness": "partial",
            "missing": [
                {"component": "plugin:companion_a:fictional", "reason": "provider_timeout"}
            ],
            "package_bytes": 128 * 1024**2,
            "verified_files": 2,
        },
        "peak_rss_bytes": 64 * 1024**2,
        "peak_temporary_bytes": 256 * 1024**2,
        "peak_wal_bytes": 1024**2,
        "errors": [{"index": 10, "type": "CaptureError"}],
        "capture_gate_hold_ms": {"count": 1, "p50": 251, "p95": 251, "p99": 251, "max": 251},
        "capture_gate_wait_ms": None,
        "capture_hold_exceeded_250ms": True,
        "capture_wait_exceeded_2000ms": True,
        "backup_load_coverage_ratio": 0.2,
        "backup_load_coverage_seconds": 19 + 7429 / 10**4,
    }


def test_publishable_summary_preserves_failures_limits_and_precision():
    text = benchmark().render_summary(
        {"seed": 0x11DA9, "script_sha256": "a" * 64, "background_load": "concurrent tests"},
        [adverse_result()],
    )
    for required in (
        "partial",
        "provider_timeout",
        "CaptureError",
        "true",
        "20.000%",
        "98.714",
        "251.000",
        "concurrent tests",
    ):
        assert required in text
    assert "128.000 MiB" in text
    assert str(128 * 1024**2) not in text
    assert str(0x11DA9) not in text
    assert "0x11da9" in text
    assert str(adverse_result()["backup"]["seconds"]) not in text
    assert "未测量" in text
    assert "a" * 64 in text


def test_display_rounding_does_not_hide_incomplete_coverage_or_gate_breach():
    result = adverse_result()
    result["backup_load_coverage_ratio"] = 1 - 1 / 10**7
    result["capture_gate_hold_ms"] = {
        "count": 1,
        **{key: 250 + 1 / 10**4 for key in ("p50", "p95", "p99", "max")},
    }
    text = benchmark().render_summary({}, [result])
    assert "100.000%" in text
    assert "负载未覆盖完整备份（按未舍入值）：true" in text
    assert "250.000" in text
    assert "捕获持有超过 250 ms：true" in text


def test_large_row_count_uses_exact_thousand_row_unit():
    result = adverse_result()
    result["scale_parameters"] = (32 * 1024, 8, 1024)
    text = benchmark().render_summary({}, [result])
    assert "32.768 千行" in text
    assert str(32 * 1024) not in text


@pytest.mark.asyncio
async def test_main_stdout_does_not_publish_raw_metrics(tmp_path, monkeypatch, capsys):
    module = benchmark()

    async def fake_case(*args, **kwargs):
        return adverse_result()

    monkeypatch.setattr(module, "run_case", fake_case)
    output = tmp_path / "summary"
    await module.main(
        SimpleNamespace(
            output=output,
            conditions_note="unit test",
            scales=["many_small_files"],
            requests=800,
            interval=0.025,
        )
    )
    assert str(128 * 1024**2) not in capsys.readouterr().out
    raw = json.loads((output / "summary.json").read_text())
    assert raw[0]["backup"]["package_bytes"] == 128 * 1024**2
    assert "provider_timeout" in (output / "summary.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.xdist_group("timed_storage")
async def test_benchmark_real_online_capture_and_fixed_load(tmp_path, request):
    module = benchmark()
    result = await module.run_case(
        tmp_path / "case",
        "small_text",
        backup=True,
        requests=30,
        interval=0.01,
        scale_override=(16, 2, 128),
    )
    backup = result["backup"]
    phases = [
        row
        for row in result["phases"]
        if row["name"] in {"online_capture", "instance_capture", "pack", "unpack_verify"}
        and "end_s" in row
    ]
    last_phase = max(phases, key=lambda row: row["end_s"], default={})
    observation = {
        "phase": last_phase.get("name", "未记录"),
        "state": backup["completeness"],
        "missing": [item.get("reason", "未记录") for item in backup["missing"]],
        "missing_phase": "未记录" if backup["missing"] else "不涉及",
        "waited_seconds": backup["seconds"],
        "capture_seconds": next(
            (row["end_s"] - row["start_s"] for row in phases if row["name"] == "instance_capture"),
            "未记录",
        ),
        "child_alive": "不涉及（备份在测试进程内执行）",
    }
    request.node.add_report_section("call", "backup", json.dumps(observation, ensure_ascii=False))
    assert result["backup"]["completeness"] == "complete", observation
    assert result["backup"]["verified_files"] > 2
    assert result["response_ms"]["count"] == 30
    assert result["write_wait_ms"]["count"] == 30
    assert result["samples_during_backup"] > 0
    assert result["peak_rss_bytes"] > 0
    assert result["peak_temporary_bytes"] >= result["backup"]["package_bytes"]
    assert result["errors"] == []
    assert result["capture_gate_hold_ms"]["count"] == 1
    assert result["capture_gate_wait_ms"]["count"] == 1
    assert all(sample["response_ms"] >= 0 for sample in result["samples"])
    assert all(sample["start_s"] >= sample["scheduled_s"] for sample in result["samples"])
    assert result["component_ms"]["commit_ms"]["count"] == 30
    assert result["component_ms"]["storage_queue_ms"]["count"] == 30
    assert result["committed_request_indices"] == list(range(30))
    assert result["persisted_counter"] == 29
    assert not result["owner_thread_alive_after_close"]
    assert result["snapshot_threads_alive_after_close"] == 0
    assert result["owner_status_at_end"]["ordinary"] == 0
    assert not result["owner_status_at_end"]["capture_pending"]
    assert result["resource_samples"][-1]["queued"] == 0
    assert result["loop_delay_ms"]["count"] > 0
    assert {row["name"] for row in result["phases"]} == {
        "instance_capture",
        "online_capture",
        "pack",
        "unpack_verify",
        "measurement_final_disk_scan",
        "measurement_sampler_exit",
    }
    assert all(row["end_s"] >= row["start_s"] for row in result["phases"])


@pytest.mark.asyncio
@pytest.mark.xdist_group("timed_storage")
async def test_large_asset_benchmark_uses_production_registry_and_declaration(tmp_path):
    module = benchmark()
    result = await module.run_case(
        tmp_path / "case",
        "large_asset",
        backup=True,
        requests=30,
        interval=0.01,
        scale_override=(16, 1, 128),
    )
    assert result["backup"]["completeness"] == "complete"
    assert result["backup"]["verified_assets"] == 1
    assert result["errors"] == []
    registry = tmp_path / "case/work/verified/shared/assets/registry.json"
    assert json.loads(registry.read_bytes())["registrations"][0]["companion_id"] == "companion_a"


@pytest.mark.asyncio
async def test_repeated_measurement_keeps_all_results_and_reverses_order(tmp_path, monkeypatch):
    module = benchmark()
    calls = []

    async def fake_case(directory, name, *, backup, **kwargs):
        calls.append((str(directory), backup))
        result = adverse_result()
        result["with_backup"] = backup
        return result

    monkeypatch.setattr(module, "run_case", fake_case)
    output = tmp_path / "repeated"
    await module.main(
        SimpleNamespace(
            output=output,
            conditions_note="unit",
            scales=["large_database"],
            requests=800,
            interval=0.025,
            repeats=3,
        )
    )
    assert [backup for _, backup in calls] == [False, True, True, False, False, True]
    assert len({path for path, _ in calls}) == 6
    results = json.loads((output / "summary.json").read_bytes())
    assert [row["repeat"] for row in results] == [1, 1, 2, 2, 3, 3]
    assert all(row["backup"]["completeness"] == "partial" for row in results)
    assert (output / "summary.md").read_text(encoding="utf-8").count("provider_timeout") == 6


def test_stack_diagnostics_never_include_locals_or_absolute_paths():
    import sys

    hidden_value = "fictional-sensitive-payload"
    result = benchmark().frame_locations(sys._getframe())
    encoded = json.dumps(result)
    assert hidden_value not in encoded
    assert all(set(row) == {"file", "line", "function"} for row in result)
    assert all(not Path(row["file"]).is_absolute() for row in result)


def test_diagnostic_summary_retains_adverse_stage_and_loop_evidence():
    result = adverse_result()
    result.update(
        loop_delay_ms=result["response_ms"],
        phases=[dict(name="pack", start_s=1, end_s=3, response_ms=result["response_ms"])],
        stalled_stacks=[
            dict(
                at_s=2,
                delay_ms=500,
                stack=[dict(file="fixture.py", line=12, function="blocked_commit")],
            )
        ],
    )
    text = benchmark().render_summary({}, [result])
    assert "事件循环调度延迟" in text
    assert "| pack | 1.000 | 3.000 | 100.000 |" in text
    assert "fixture.py:12 blocked_commit" in text
    assert "只表示时间关联" in text


def test_long_measurement_counts_keep_exact_values_and_pass_public_scan(tmp_path):
    import shlex
    import subprocess
    import sys

    import yaml

    result = adverse_result()
    count = 16 * 1024 + 3
    result["loop_delay_ms"] = dict(result["response_ms"], count=count)
    result["stalled_stacks"] = [dict(stack=[dict(file="fixture.py", line=12, function="waiting")])]
    text = benchmark().render_summary({}, [result, result])
    line = next(row for row in text.splitlines() if row.startswith("| 事件循环调度延迟 |"))
    displayed = line.split("|")[2].strip()
    assert displayed == "16 387"
    assert int(displayed.replace(" ", "")) == count
    assert result["loop_delay_ms"]["count"] == count
    output = tmp_path / "summary.md"
    output.write_text(text, encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    program = shlex.split(config["repos"][0]["hooks"][0]["entry"])[2]
    checked = subprocess.run(
        [sys.executable, "-c", program, "--message", str(output)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
