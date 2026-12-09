"""A4.1：MockClock、假启动器和无外部副作用的停止验收。"""

import asyncio
import errno
import sys

import pytest

from clytie.plugin_host.locking import OperationBusy
from clytie.sdk import ChannelState, ChannelUnavailable, PluginUnavailable
from clytie.sdk.channel import channel_state
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import ShutdownCancelled, read
from clytie.supervisor.companion import startup_reason
from clytie.supervisor.service import FATAL, Supervisor


async def spin():
    for _ in range(40):
        await MockClock().sleep(0)


class FakeChild:
    def __init__(self, *, stop=True, ack=True):
        self.queue = asyncio.Queue()
        self.commands = []
        self.exited = asyncio.Event()
        self.code = None
        self.auto_stop, self.ack = stop, ack
        self.killed = False

    def identity(self):
        from clytie.plugin_host.locking import process_identity

        return process_identity()

    async def send(self, msg):
        self.commands.append(msg)
        if msg["type"] == "stop" and self.auto_stop:
            await self.queue.put(
                dict(
                    type="stop_result",
                    seq=1,
                    result=dict(
                        state="stopped", stopped=["fake-plugin"], not_stopped={}, reason=None
                    ),
                )
            )
            await self.exit(0)
        if msg["type"] == "silence" and self.ack:
            await self.queue.put(dict(type="silence_ack", seq=msg["seq"]))

    async def receive(self):
        return await self.queue.get()

    async def wait(self):
        await self.exited.wait()
        return self.code

    async def exit(self, code):
        self.code = code
        await self.queue.put(None)
        self.exited.set()

    async def kill(self):
        self.killed = True
        await self.exit(1)

    async def ready(self):
        await self.queue.put(dict(type="ready", seq=1))

    async def heartbeat(self, **fields):
        await self.queue.put(dict(type="heartbeat", seq=2, **fields))


class FakeLauncher:
    def __init__(self, **options):
        self.children = []
        self.options = options

    async def launch(self, cid):
        child = FakeChild(**self.options)
        self.children.append((cid, child))
        return child


async def make(tmp_path, *, config=None, count=1, **options):
    clock = MockClock()
    launcher = FakeLauncher(**options)
    svc = Supervisor(
        tmp_path, [f"companion_{i}" for i in range(count)], launcher, clock, config=config
    )
    await svc.start()
    await spin()
    for _, child in launcher.children:
        await child.ready()
    await spin()
    return svc, launcher, clock


async def test_single_instance_lock_and_status(tmp_path):
    svc, launcher, clock = await make(tmp_path)
    other = Supervisor(tmp_path, [], launcher, clock)
    with pytest.raises(OperationBusy):
        await other.start()
    await svc.stop()
    assert (tmp_path / "run/supervisor.lock").exists()
    await other.start()
    await other.stop()


async def test_backoff_failure_limit_and_stability(tmp_path):
    svc, launcher, clock = await make(tmp_path)
    for i, delay in enumerate([10, 30, 60, 120]):
        await launcher.children[-1][1].exit(1)
        await spin()
        assert svc.rows["companion_0"]["state"] == "backoff"
        clock.advance(delay - 1)
        await spin()
        assert len(launcher.children) == i + 1
        clock.advance(1)
        await spin()
        await launcher.children[-1][1].ready()
        await spin()
    await launcher.children[-1][1].exit(1)
    await spin()
    assert svc.rows["companion_0"]["state"] == "restart_stopped"
    assert "restart_stopped:companion_0" in svc.problems
    await svc.restart("companion_0")
    await spin()
    await launcher.children[-1][1].ready()
    await spin()
    svc.rows["companion_0"]["failures"] = 3
    for _ in range(60):
        clock.advance(10)
        await launcher.children[-1][1].heartbeat()
        await spin()
    assert svc.rows["companion_0"]["failures"] == 0
    await svc.stop()


@pytest.mark.parametrize("reason", sorted(FATAL))
async def test_fatal_blocked(tmp_path, reason):
    svc, launcher, clock = await make(tmp_path)
    child = launcher.children[0][1]
    await child.queue.put(dict(type="fatal", seq=2, reason=reason))
    await child.exit(1)
    await spin()
    assert svc.rows["companion_0"]["state"] == "blocked"
    clock.advance(600)
    await spin()
    assert len(launcher.children) == 1
    await svc.stop()


async def test_hang_and_silence_ack_timeout(tmp_path):
    svc, launcher, clock = await make(tmp_path, ack=False)
    task = asyncio.create_task(svc.silence(True))
    await spin()
    clock.advance(5)
    await spin()
    assert not task.done()
    await launcher.children[-1][1].ready()
    await spin()
    await task
    assert launcher.children[0][1].killed
    assert read(tmp_path / "supervisor/silence.json")["on"]
    await spin()
    clock.advance(30)
    await spin()
    assert launcher.children[-1][1].killed
    await svc.stop()


async def test_health_auth_quota_unknown_protocol(tmp_path):
    svc, launcher, clock = await make(tmp_path)
    child = launcher.children[0][1]
    await child.queue.put(dict(type="fictional_unknown", seq=1))
    await child.heartbeat(
        model="auth_invalid",
        channels={"fake": "auth_invalid"},
        quota_exhausted=True,
        sending=2,
        inflight_tasks=1,
        chats={"running": 2, "queued": 4},
        tasks={"running": 1, "queued": 3},
    )
    await spin()
    clock.advance(5)
    await spin()
    value = read(tmp_path / "run/health.json")
    assert value["companions"]["companion_0"]["state"] == "degraded"
    assert value["companions"]["companion_0"]["sending"] == 2
    assert value["companions"]["companion_0"]["chats"] == {"running": 2, "queued": 4}
    assert value["companions"]["companion_0"]["tasks"] == {"running": 1, "queued": 3}
    assert len(launcher.children) == 1
    assert any(entry[1] == "supervisor.unknown_type" for entry in svc.log.entries)
    await svc.stop()


async def test_outage_heartbeat_projects_only_safe_fields_and_clears_on_exit(tmp_path):
    svc, launcher, clock = await make(tmp_path)
    cid, child = launcher.children[0]
    outage = {"started_at": clock.now().isoformat(), "pending": 0}
    try:
        await child.heartbeat(model_outage={**outage, "text": "fictional"})
        await spin()
        clock.advance(5)
        await spin()
        await svc.flush_health()
        assert read(tmp_path / "run/health.json")["companions"][cid]["model_outage"] == outage
        await child.heartbeat(model_outage={**outage, "pending": True})
        await spin()
        assert not svc.rows[cid].get("model_outage")
        await child.heartbeat(model_outage=outage)
        await spin()
        await child.exit(0)
        await spin()
        assert not svc.rows[cid].get("model_outage")
    finally:
        await svc.stop()


async def test_shutdown_cancel_preserves_all_results(tmp_path):
    svc, launcher, clock = await make(tmp_path, count=2, stop=False)
    task = asyncio.create_task(svc.stop())
    await spin()
    task.cancel()
    await spin()
    assert not task.done()
    for _, child in launcher.children:
        await child.queue.put(
            dict(
                type="stop_result",
                seq=2,
                result=dict(state="stopped", stopped=["fake"], not_stopped={}, reason=None),
            )
        )
        await child.exit(0)
    with pytest.raises(ShutdownCancelled) as info:
        await task
    assert set(info.value.result) == {"companion_0", "companion_1"}
    assert all(r["stopped"] == ["fake"] for r in info.value.result.values())


async def test_stop_timeout_and_session_ending_order(tmp_path):
    svc, launcher, clock = await make(tmp_path, stop=False)
    task = asyncio.create_task(svc.session_ending())
    await spin()
    assert [m["type"] for m in launcher.children[0][1].commands] == ["session_ending", "stop"]
    assert "session_ending" in (tmp_path / "supervisor/audit.jsonl").read_text()
    clock.advance(120)
    await spin()
    result = await task
    assert result["companion_0"]["reason"] == "timeout_killed"


async def test_wait_escalation_timeout(tmp_path):
    svc, launcher, clock = await make(tmp_path, stop=False)
    task = asyncio.create_task(svc.stop("wait"))
    await spin()
    for _ in range(12):
        clock.advance(10)
        await launcher.children[0][1].heartbeat()
        await spin()
    assert not task.done()
    await svc.escalate()
    await spin()
    for _ in range(12):
        clock.advance(10)
        await launcher.children[0][1].heartbeat()
        await spin()
    assert (await task)["companion_0"]["reason"] == "timeout_killed"


def test_sdk_optional_state_and_startup_codes():
    assert channel_state(object()) == ChannelState()
    assert isinstance(ChannelUnavailable("auth_invalid"), PluginUnavailable)
    assert startup_reason("auth_invalid") == "auth_invalid"
    assert startup_reason("quota_exhausted") == "quota_exhausted"
    assert startup_reason("transient") is None
    assert startup_reason(None) is None
    assert startup_reason("fictional_code") == "required_plugin_failed"


async def test_status_stopping_uses_lock_metadata_without_health_rewrite(tmp_path):
    from clytie.supervisor.entry import status

    svc, launcher, clock = await make(tmp_path, stop=False)
    await svc.flush_health()
    before = (tmp_path / "run/health.json").read_bytes()
    closing = asyncio.create_task(svc.stop())
    await spin()
    assert status(tmp_path)["health"]["state"] == "stopping"
    assert (tmp_path / "run/health.json").read_bytes() == before
    clock.advance(120)
    await spin()
    await closing
    assert status(tmp_path)["stale"] and not status(tmp_path)["running"]


def test_process_creation_and_session_adapter(monkeypatch):
    import subprocess

    from clytie.supervisor import processes, signals

    monkeypatch.setattr(processes.sys, "platform", "linux")
    assert processes.creation(detached=True) == {"start_new_session": True}
    assert processes.creation() == {"start_new_session": True}
    monkeypatch.setattr(processes.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 1024, raising=False)
    assert processes.creation(detached=True)["creationflags"] == 8
    assert processes.creation()["creationflags"] == 512 | 1024
    handler = signals.SessionEvents.__new__(signals.SessionEvents)
    called = []
    handler.callback = lambda: called.append("session_ending")
    handler.notify()
    assert called == ["session_ending"]


async def test_backoff_reuses_final_delay_and_finalizes_before_unlock(tmp_path):
    from clytie.supervisor.entry import status

    svc, launcher, clock = await make(tmp_path, config={"restart": {"max_failures": 7}})
    for delay in (10, 30, 60, 120, 300, 300):
        count = len(launcher.children)
        await launcher.children[-1][1].exit(1)
        await spin()
        clock.advance(delay - 1)
        await spin()
        assert len(launcher.children) == count
        clock.advance(1)
        await spin()
        await launcher.children[-1][1].ready()
        await spin()
    finalized = []

    async def finalize():
        assert status(tmp_path)["running"]
        finalized.append(True)

    svc.finalize = finalize
    await svc.stop()
    assert finalized == [True]
    assert not status(tmp_path)["running"]


async def test_external_fake_summary_and_no_message_content(tmp_path):
    class External:
        async def status(self):
            return {"id": "fake-external", "state": "offline"}

        async def start(self):
            pass

        async def stop(self):
            pass

    svc, launcher, clock = await make(tmp_path)
    svc.external = [External()]
    await launcher.children[-1][1].heartbeat(model="unknown", content="fictional-sensitive-content")
    await spin()
    clock.advance(5)
    await svc.flush_health()
    value = read(tmp_path / "run/health.json")
    assert value["external"] == [{"id": "fake-external", "state": "offline"}]
    assert "fictional-sensitive-content" not in str(value)
    assert "fictional-sensitive-content" not in str(svc.problems)
    await svc.stop()


async def test_stop_uses_total_budget_not_heartbeat_budget(tmp_path):
    svc, launcher, clock = await make(tmp_path, stop=False)
    closing = asyncio.create_task(svc.stop())
    await spin()
    clock.advance(30)
    await spin()
    assert not launcher.children[-1][1].killed
    assert not closing.done()
    clock.advance(90)
    await spin()
    assert (await closing)["companion_0"]["reason"] == "timeout_killed"


async def test_health_file_write_failure_does_not_end_monitoring(tmp_path, monkeypatch):
    import clytie.supervisor.service as service

    svc, _, clock = await make(tmp_path)
    original = service.write
    attempts = []

    def busy_once(path, value):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError("fictional sharing violation")
        original(path, value)

    monkeypatch.setattr(service, "write", busy_once)
    try:
        clock.advance(5)
        await spin()
        assert len(attempts) == 1
        assert not svc.ticker.done()
        clock.advance(1)
        await spin()
        assert len(attempts) == 2
        assert read(tmp_path / "run/health.json")["companions"]["companion_0"]["state"] == "running"
    finally:
        await svc.stop()


@pytest.mark.parametrize("session", [False, True])
async def test_terminal_stop_audit_source(tmp_path, session):
    import json

    svc, _, _ = await make(tmp_path)
    if session:
        await svc.session_ending(source="terminal")
    else:
        await svc.stop(source="terminal")
    rows = [
        json.loads(line) for line in (tmp_path / "supervisor/audit.jsonl").read_text().splitlines()
    ]
    actions = {"stop", "session_ending"} if session else {"stop"}
    selected = [r for r in rows if r["operation"] in actions]
    assert len(selected) == len(actions)
    assert all(r["source"] == "terminal" for r in selected)


def test_status_chinese_counts_and_pending_migration(tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    import clytie.api
    from clytie.supervisor.entry import run

    monkeypatch.setattr(
        clytie.api,
        "local_supervisor_status",
        lambda home: {
            "running": True,
            "health": {
                "undelivered": 2,
                "companions": {
                    "companion_a": {
                        "state": "stopping",
                        "sending": 3,
                        "inflight_tasks": 1,
                        "silence_status": "pending_migrating",
                        "migration_stalled": True,
                    }
                },
            },
        },
    )
    assert run(Namespace(action="status", home=tmp_path, json=False)) == 0
    output = capsys.readouterr().out
    assert "2 条通知未送达" in output
    assert "还有 3 条消息正在发送 / 1 个任务在执行" in output
    assert "静默待确认（迁移中，尚未连接平台）" in output
    assert "startup_stalled" in output


async def assert_latest_exit_reason(svc, notifier, clock, home):
    import json

    clock.advance(5)
    await spin()
    row = svc.rows["companion_0"]
    assert row["state"] == "restart_stopped"
    assert row["restart_reason"] == "process_exit"
    assert (
        read(home / "run/health.json")["companions"]["companion_0"]["restart_reason"]
        == "process_exit"
    )
    audit = [
        json.loads(line) for line in (home / "supervisor/audit.jsonl").read_text().splitlines()
    ]
    assert [r for r in audit if r["operation"] == "crashed"][-1]["reason"] == "process_exit"
    notices = [n for n in notifier.calls if n.dedupe_key == "restart_stopped:companion_0"]
    assert len(notices) == 1 and notices[0].body.endswith("process_exit")


@pytest.mark.parametrize("exit_code", [0, 1])
async def test_heartbeat_restart_does_not_leak_reason_into_next_exit(tmp_path, exit_code):
    from .test_supervisor_runtime import FakeNotifier

    svc, launcher, clock = await make(
        tmp_path, config={"restart": {"max_failures": 2, "backoff_seconds": [1]}}
    )
    notifier = FakeNotifier(clock)
    svc.notifications.plugins = [(notifier, False)]
    clock.advance(30)
    await spin()
    assert svc.rows["companion_0"]["restart_reason"] == "heartbeat_timeout"
    clock.advance(1)
    await spin()
    child = launcher.children[-1][1]
    await child.ready()
    await spin()
    # Health may retain the last reason; it is not evidence of a failure this round.
    assert svc.rows["companion_0"]["restart_reason"] == "heartbeat_timeout"
    await child.exit(exit_code)
    await spin()
    if exit_code:
        await assert_latest_exit_reason(svc, notifier, clock, tmp_path)
    else:
        assert svc.rows["companion_0"]["state"] == "stopped"
        assert len(launcher.children) == 2
        assert not notifier.calls
    await svc.stop()


@pytest.mark.parametrize("reason", ["manual", "silence_timeout"])
async def test_explicit_restart_does_not_leak_reason_into_crash(tmp_path, reason):
    from .test_supervisor_runtime import FakeNotifier

    svc, launcher, clock = await make(tmp_path, ack=False, config={"restart": {"max_failures": 1}})
    notifier = FakeNotifier(clock)
    svc.notifications.plugins = [(notifier, False)]
    pending = None
    if reason == "manual":
        await svc.restart("companion_0")
    else:
        pending = asyncio.create_task(svc.silence(True))
        await spin()
        clock.advance(5)
    await spin()
    child = launcher.children[-1][1]
    await child.ready()
    await spin()
    if pending:
        await pending
    assert svc.rows["companion_0"]["restart_reason"] == reason
    await child.exit(1)
    await spin()
    await assert_latest_exit_reason(svc, notifier, clock, tmp_path)
    await svc.stop()


@pytest.mark.parametrize("code", [5, 32, None])
def test_state_read_retries_windows_sharing_until_success(tmp_path, monkeypatch, code):
    from clytie.supervisor import common

    path = tmp_path / "health.json"
    path.write_bytes(b'{"valid":true}')
    original = type(path).read_bytes
    calls = []

    def read_bytes(self):
        calls.append(self)
        if len(calls) <= 2:
            error = PermissionError(errno.EACCES, "Permission denied")
            if code is not None:
                error.winerror = code
            raise error
        return original(self)

    monkeypatch.setattr(common, "platform", "win32")
    monkeypatch.setattr(type(path), "read_bytes", read_bytes)
    assert read(path) == {"valid": True}
    assert calls == [path] * 3


@pytest.mark.parametrize(
    "platform,code,retry",
    [
        ("linux", 5, False),
        ("linux", None, False),
        ("win32", 19, False),
        ("win32", 32, True),
        ("win32", None, True),
    ],
)
def test_state_read_propagates_error_with_bounded_wait(
    tmp_path, monkeypatch, platform, code, retry
):
    from clytie.supervisor import common

    path = tmp_path / "health.json"
    error = PermissionError(errno.EACCES, "Permission denied")
    if code is not None:
        error.winerror = code
    waits = []
    calls = []

    def fail(self):
        calls.append(self)
        raise error

    monkeypatch.setattr(common, "platform", platform)
    monkeypatch.setattr(type(path), "read_bytes", fail)
    monkeypatch.setattr(common.SystemClock, "monotonic", lambda self: sum(waits))
    monkeypatch.setattr(common.Event, "wait", lambda self, delay: waits.append(delay))
    with pytest.raises(PermissionError) as caught:
        read(path)
    assert caught.value is error
    if retry:
        assert calls == [path] * (len(waits) + 1)
        assert sum(waits) == pytest.approx(0.2) and all(wait <= 0.01 for wait in waits)
    else:
        assert calls == [path] and not waits


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows file sharing semantics")
def test_state_read_recovers_after_exclusive_handle_closes(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes
    from threading import Event, Thread

    path = tmp_path / "health.json"
    path.write_bytes(b'{"valid":true}')
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    first_denial = Event()
    denied = []
    real_read = type(path).read_bytes

    def observe_read(self):
        try:
            return real_read(self)
        except PermissionError as exc:
            denied.append((exc.errno, getattr(exc, "winerror", None)))
            first_denial.set()
            raise

    monkeypatch.setattr(type(path), "read_bytes", observe_read)
    handle = create(
        str(path), 1 << 31, 0, None, 3, 0x80, None
    )  # GENERIC_READ, no sharing, OPEN_EXISTING
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    def release():
        first_denial.wait()
        Event().wait(0.05)
        assert close(handle)

    worker = Thread(target=release)
    worker.start()
    try:
        assert read(path) == {"valid": True}
        assert denied and denied[0] == (errno.EACCES, None)
    finally:
        first_denial.set()
        worker.join()
