"""SDK 0.25 常驻子进程契约，工作命令只收发虚构数据。"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from clytie.clock import SystemClock
from clytie.plugin_host.locking import process_identity
from clytie.plugin_host.processes import ProcessPool
from clytie.sdk import CancelToken
from clytie.sdk.testing import MockClock
from clytie.supervisor.companion import Companion

from .host_helpers import SOURCE, enable, plugin


def companion_with_worker(tmp_path, source=SOURCE):
    plugin(tmp_path, "sample-worker", source, permissions=["subprocess"])
    return Companion(tmp_path, "companion_a", MockClock(), repo_root=Path(__file__).parents[1])


async def test_worker_stdio_directory_arguments_eof_and_stderr_count(tmp_path):
    companion = companion_with_worker(tmp_path)
    runtime = await enable(companion.host, "sample-worker")
    code = """
import json, os, sys
print(json.dumps([os.getcwd(), sys.argv[1], os.environ['WORKER_OPTION']]), flush=True)
sys.stderr.buffer.write(b'fictional private audio')
sys.stdout.buffer.write(sys.stdin.buffer.readline())
"""
    literal = "fictional & echo untouched"
    try:
        handle = await runtime.ctx.subprocess.start(
            [sys.executable, "-c", code, literal], env={"WORKER_OPTION": "sample"}
        )
        line = await handle.read_line(CancelToken())
        directory, argument, option = json.loads(line)
        assert (Path(directory), argument, option) == (runtime.storage.path, literal, "sample")
        assert handle.returncode is None
        await handle.write(b"fictional line\n")
        assert await handle.read_line(CancelToken()) == b"fictional line\n"
        assert await handle.read_line(CancelToken()) is None
        await handle.stop()
        assert handle.returncode == 0
        assert (
            "info",
            "subprocess.stderr_drained",
            {"byte_count": len(b"fictional private audio")},
        ) in companion.log.entries
        assert "fictional private audio" not in repr(companion.log.entries)
    finally:
        await companion.host.close()


async def test_limit_overrun_ends_worker_and_frees_slot(tmp_path):
    companion = companion_with_worker(tmp_path)
    runtime = await enable(companion.host, "sample-worker")
    start = runtime.ctx.subprocess.start
    waiting = "import threading; threading.Event().wait()"
    try:
        first = await start([sys.executable, "-c", waiting])
        large = await start(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'x' * (8 * 1024 * 1024)); " + waiting,
            ],
            max_line_bytes=8,
        )
        with pytest.raises(RuntimeError, match="limit"):
            await start([sys.executable, "-c", waiting])
        with pytest.raises(ValueError, match="oversized"):
            await large.read_line(CancelToken())
        assert large.returncode is not None
        replacement = await start([sys.executable, "-c", waiting])
        cancel = CancelToken()
        read = asyncio.create_task(first.read_line(cancel))
        cancel.cancel("test")
        with pytest.raises(asyncio.CancelledError):
            await read
        await replacement.stop(timeout_s=0)
        assert replacement.returncode is not None
    finally:
        await companion.host.close()
    assert first.returncode is not None


async def test_cancelled_start_and_concurrent_close_reclaim_late_child():
    pool = ProcessPool()
    entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class PendingChild:
        returncode = None

        async def stop(self, timeout_s=5):
            stopped.set()
            self.returncode = 0

    async def launch():
        entered.set()
        await release.wait()
        return PendingChild()

    task = asyncio.create_task(pool.start(launch))
    await entered.wait()
    task.cancel()
    closing = asyncio.create_task(pool.close())
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await closing
    assert stopped.is_set()
    with pytest.raises(RuntimeError, match="stopped"):
        await pool.start(launch)


@pytest.mark.parametrize("phase", ["disable", "failed_start"])
async def test_plugin_lifecycle_reaps_worker_and_its_descendant(tmp_path, phase):
    # The descendant inherits the worker's pipes and stays alive until the tree is stopped.
    descendant = "import os, threading; print(os.getpid(), flush=True); threading.Event().wait()"
    parent = (
        "import subprocess, sys, threading; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, start_new_session=sys.platform.startswith('linux')); "
        "threading.Event().wait()"
    )
    source = SOURCE.replace(
        "self.seen = []",
        "import sys\n        from clytie.sdk import CancelToken\n"
        f"        self.handle = await ctx.subprocess.start([sys.executable, '-c', {parent!r}])\n"
        "        self.child_pid = int(await self.handle.read_line(CancelToken()))"
        + ('\n        raise RuntimeError("fictional")' if phase == "failed_start" else ""),
    )
    companion = companion_with_worker(tmp_path, source)
    host = companion.host
    try:
        plan = host.plan_enable("companion_a", "sample-worker")
        result = await host.apply(plan.plan_id)
        worker = host.runtimes["companion_a", "sample-worker"].plugin
        if phase == "disable":
            assert not result["failed"]
            plan = host.plan_disable("companion_a", "sample-worker")
            await host.apply(plan.plan_id)
        else:
            assert result["failed"] == ["sample-worker"]
        assert worker.handle.returncode is not None
        assert await worker.handle.read_line(CancelToken()) is None
        # Windows can report pipe EOF before it signals the descendant's process handle.
        clock = SystemClock()
        deadline = clock.monotonic() + 10
        while True:
            try:
                process_identity(worker.child_pid)
            except OSError:
                break
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                pytest.fail(f"descendant still running 10 seconds after {phase}")
            await clock.sleep(min(0.05, remaining))
    finally:
        await host.close()
