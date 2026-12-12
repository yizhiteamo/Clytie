"""One-shot SDK processes use real pipes with synthetic Python commands only."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from clytie.clock import SystemClock
from clytie.plugin_host.locking import process_identity

from .host_helpers import enable
from .test_host_processes import companion_with_worker


@pytest.fixture
async def worker(tmp_path):
    companion = companion_with_worker(tmp_path)
    try:
        yield (await enable(companion.host, "sample-worker")).ctx, companion.clock
    finally:
        await companion.host.close()


async def test_run_input_eof_env_and_limits(worker, monkeypatch):
    worker, _ = worker
    monkeypatch.setenv("FICTIONAL_SECRET", "do not inherit")
    monkeypatch.setenv("DOCKER_CONTEXT", "test-engine")
    monkeypatch.setenv("LANG", "C")
    code = """import os,sys,json
data=sys.stdin.buffer.read()
print(json.dumps([data.hex(),os.getcwd(),*(os.getenv(x) for x in ("FICTIONAL_SECRET","EXPLICIT","DOCKER_CONTEXT","LANG","PATH"))]))
sys.stderr.buffer.write(b'err')
"""
    for inherit in [False, True]:
        result = await worker.subprocess.run(
            [sys.executable, "-c", code],
            timeout_s=10,
            input=bytes(range(256)),
            env={"EXPLICIT": "yes"},
            inherit_env=inherit,
        )
        assert result.returncode == 0 and result.stderr == b"err"
        data, cwd, inherited_value, explicit, docker, lang, path = json.loads(result.stdout)
        assert Path(cwd) == worker.storage.path and data == bytes(range(256)).hex()
        assert inherited_value == ("do not inherit" if inherit else None)
        assert (explicit, docker, lang) == ("yes", "test-engine", "C") and path
    old = await worker.subprocess.run([sys.executable, "-c", code], timeout_s=10)
    assert json.loads(old.stdout)[0] == "" and json.loads(old.stdout)[2] == "do not inherit"
    limited = await worker.subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys;sys.stdout.buffer.write(b'x'*100_000);sys.stderr.buffer.write(b'y'*100_000)",
        ],
        timeout_s=10,
        max_output_bytes=17,
    )
    assert limited.truncated and len(limited.stdout) + len(limited.stderr) == 17


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
async def test_run_reaps_descendant_before_return(worker, mode):
    worker, mock = worker
    child = "import threading; threading.Event().wait()"
    code = f"""import sys,subprocess,pathlib,threading
p=subprocess.Popen([sys.executable,'-c',{child!r}],start_new_session=sys.platform.startswith('linux'))
pathlib.Path('child').write_text(str(p.pid))
threading.Event().wait()"""
    clock = SystemClock()
    path = worker.storage.path / "child"
    task = asyncio.create_task(worker.subprocess.run([sys.executable, "-c", code], timeout_s=10))
    deadline = clock.monotonic() + 10
    try:
        while not path.exists() or not path.read_text():
            assert clock.monotonic() < deadline and not task.done()
            await clock.sleep(0.02)
        pid = int(path.read_text())
        if mode == "cancel":
            task.cancel()
        else:
            mock.advance(11)
        done, _ = await asyncio.wait([task], timeout=10)
        assert task in done
        with pytest.raises(asyncio.CancelledError if mode == "cancel" else TimeoutError):
            await task
        deadline = clock.monotonic() + 5
        while True:
            try:
                process_identity(pid)
            except OSError:
                break
            assert clock.monotonic() < deadline
            await clock.sleep(0.02)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_clean_environment_allowlist(monkeypatch):
    from clytie.plugin_host.processes import process_env

    required = "PATH PATHEXT SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE TEMP TMP TMPDIR HOME USERPROFILE LOCALAPPDATA APPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) LANG LC_ALL DOCKER_CONTEXT DOCKER_HOST".split()
    private = [
        "DOCKER_AUTH_CONFIG",
        "DOCKER_TOKEN",
        "CLYTIE_BAIT",
        "FICTIONAL_PASSWORD",
        "PYTHONPATH",
    ]
    for name in required + private:
        monkeypatch.setenv(name, "fictional")
    filtered = process_env(False, {"LANG": "explicit"})
    assert filtered["LANG"] == "explicit"
    assert all(name in filtered for name in required)
    assert not any(name in filtered for name in private)
