"""Failure paths of the offline backup worker harness."""

import subprocess

import pytest

from clytie.backup.io_control import IoControl

from . import test_backup_workers as workers

HANDSHAKE = """
import sys
print('{"type":"ready"}', flush=True)
assert sys.stdin.readline().strip() == 'start'
print('{"type":"started"}', flush=True)
"""


def assert_reaped(process):
    assert process.poll() is not None
    assert not process.controller.is_alive()
    assert process.stdin.closed and process.stdout.closed and process.stderr.closed


def test_incomplete_handshake_reports_checkpoint_and_reaps_child(tmp_path, monkeypatch):
    children = []
    launch = subprocess.Popen

    def record(*args, **kwargs):
        process = launch(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", record)
    for reply, reason in [
        ("", "EOFError"),
        ("malformed", "JSONDecodeError"),
        ('{"type":"result"}', "received result"),
    ]:
        script = HANDSHAKE
        if reply:
            script += f"print({reply!r}, flush=True)\nsys.stdin.readline()\n"
        monkeypatch.setattr(workers, "HOOK_WORKER", script)
        with pytest.raises(AssertionError, match=f"waiting for checkpoint: {reason}"):
            with workers.started_worker(tmp_path, "a" * 32, "fixture", tmp_path):
                pytest.fail("unexpected checkpoint")
        assert_reaped(children.pop())


def test_body_failure_survives_cleanup_error(tmp_path, monkeypatch):
    script = (
        HANDSHAKE
        + """print('{"type":"checkpoint"}', flush=True)
sys.stdin.readline()
"""
    )
    monkeypatch.setattr(workers, "HOOK_WORKER", script)
    finish = IoControl.ended

    async def fail_after_cleanup(self, session, *, confirmed):
        await finish(self, session, confirmed=confirmed)
        raise OSError("cleanup marker")

    monkeypatch.setattr(IoControl, "ended", fail_after_cleanup)
    with pytest.raises(RuntimeError, match="body marker") as error:
        with workers.started_worker(tmp_path, "b" * 32, "fixture", tmp_path) as child:
            raise RuntimeError("body marker")
    assert isinstance(error.value.__cause__, OSError)
    assert_reaped(child)
