"""Real worker ownership and failed switches in the offline host."""

import asyncio
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from clytie.plugin_host import PluginHost
from clytie.plugin_host.exchange import frame
from clytie.plugin_host.isolated import IsolatedPackage
from clytie.plugin_host.manifests import read_manifest
from clytie.plugin_host.processes import ManagedProcess
from clytie.sdk import CancelToken
from clytie.sdk.testing.samples import sample_invocation
from clytie.sdk.types import ToolCall

from .host_helpers import ROOT, enable, plugin
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_isolated_tools import wait_for
from .tool_update_helpers import PACKAGE, SOURCE, TOOL, running, stage

CID = "companion_a"
pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


def test_entry_compiles_only_the_bytes_it_verified(tmp_path, monkeypatch):
    manifest = read_manifest(plugin(tmp_path, "entry-check", "class Plugin: pass"), repo_root=ROOT)
    entry = manifest.path.with_name("plugin.py")
    approved = entry.read_bytes()
    digest = hashlib.sha256(approved).hexdigest()
    read, reads = Path.read_bytes, []

    def replace_after_read(path):
        data = read(path)
        if path == entry:
            reads.append(data)
            entry.write_bytes(b"raise AssertionError('unapproved entry')")
        return data

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    cls, _ = PluginHost._entry(manifest, 1, entry_digest=digest)
    assert cls.__name__ == "Plugin" and reads == [approved]
    with pytest.raises(ValueError, match="digest"):
        PluginHost._entry(manifest, 2, entry_digest=digest)


def observe_launches(monkeypatch):
    launched, start = [], IsolatedPackage.start

    async def observe(worker, ctx):
        launched.append(worker)
        return await start(worker, ctx)

    monkeypatch.setattr(IsolatedPackage, "start", observe)
    return launched


@contextmanager
def hold_child_wait(monkeypatch, child):
    release, waiting = asyncio.Event(), asyncio.Event()
    wait = child.wait

    async def delayed():
        waiting.set()
        await release.wait()
        return await wait()

    monkeypatch.setattr(child, "wait", delayed)
    try:
        yield waiting
    finally:
        release.set()


async def test_exit_event_does_not_replace_real_wait_on_original_child(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        stage(directory)
        launched = observe_launches(monkeypatch)
        child = old.child
        with hold_child_wait(monkeypatch, child) as waiting:
            update = asyncio.create_task(h.update_tool(CID, PACKAGE))
            await wait_for(lambda: waiting.is_set() or update.done())
            assert old.process._exited.is_set() and child.returncode == 0
            assert waiting.is_set() and not old.process.reaped(child)
            assert old.unsettled and not old.exited_cleanly and not launched
            assert not update.done() and not h.registrations(CID, "tool")
        await wait_for(update.done)
        assert (await update).outcome == "published"
        (new,) = launched
        assert old.exited_cleanly and old.process.reaped(child)
        assert not old.process.reaped(new.child) and new.ready


@pytest.mark.parametrize("cause", ["stop_error", "stuck_callback", "wait_error"])
async def test_unproven_stop_never_launches_candidate(tmp_path, monkeypatch, cause):
    source = SOURCE.replace("VERSION", "1.0.0")
    if cause == "stop_error":
        source = source.replace("self.ctx = None", "raise RuntimeError()")
    elif cause == "stuck_callback":
        source = source.replace("self.ctx = None", "await self.ctx.clock.sleep(20)")
    async with running(tmp_path, monkeypatch, source=source) as (h, old, directory):
        stage(directory)
        launched = observe_launches(monkeypatch)
        wait = old.child.wait

        async def failed_wait():
            raise OSError("unconfirmed wait")

        if cause == "wait_error":
            monkeypatch.setattr(old.child, "wait", failed_wait)
        update = asyncio.create_task(h.update_tool(CID, PACKAGE))
        if cause == "stuck_callback":
            await wait_for(lambda: old.serving or update.done())
            if update.done():
                old._retire()
                pytest.fail(f"Update did not reach stop: {await update!r}")
            assert old.identity[2] == "stop"
            await h.clock.advance_and_drain(10)
        await wait_for(update.done)
        result = await update
        assert result.outcome == "failed" and result.write == "none"
        assert not result.available and not old.exited_cleanly
        assert not old.callbacks and old.reader.done() and old.reaper.done()
        if cause == "wait_error":
            assert old.child.returncode == 0 and old.process._exited.is_set()
            assert result.pending and not old.process.reaped(old.child)
            monkeypatch.setattr(old.child, "wait", wait)
            await old.process.reap_worker()
        else:
            expected = "TimeoutError" if cause == "stuck_callback" else "ToolFailure"
            assert old.runtime.stop_errors == [expected]
        assert old.process.reaped(old.child) and not result.pending
        assert not launched and not h.registrations(CID, "tool")


async def test_broken_pipe_keeps_live_child_pending_after_stop_fails(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        stage(directory)
        launched = observe_launches(monkeypatch)
        reap = old.process.reap_worker
        entered, release = asyncio.Event(), asyncio.Event()

        async def broken(message):
            raise BrokenPipeError

        async def hold_reap(*, graceful):
            assert not graceful
            entered.set()
            await release.wait()
            await reap()

        monkeypatch.setattr(old.process, "write", broken)
        monkeypatch.setattr(old.process, "reap_worker", hold_reap)
        update = asyncio.create_task(h.update_tool(CID, PACKAGE))
        try:
            await wait_for(lambda: entered.is_set() or update.done())
            assert entered.is_set()
            await h.clock.advance_and_drain(5)
            await wait_for(update.done)
            result = await update
            assert old.child.returncode is None and old.runtime.stop_errors == ["ToolFailure"]
            assert result.outcome == "failed" and result.pending and not result.available
            assert PACKAGE in h.pending_workers(CID)
            h.refresh()
            assert h.manifests[PACKAGE] is old.runtime.manifest
        finally:
            release.set()
            await old.join()
        assert not result.pending and old.process.reaped(old.child)
        assert not launched and not old.exited_cleanly and result.write == "none"


@pytest.mark.parametrize("phase", ["import", "start", "factory", "handshake", "late", "changed"])
async def test_private_start_fails_once_without_business_requests(tmp_path, monkeypatch, phase):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        stage(directory)
        entry = directory / "plugin.py"
        source = entry.read_text(encoding="utf-8")
        if phase == "import":
            entry.write_text("raise RuntimeError()\n" + source, encoding="utf-8")
        elif phase in {"start", "factory"}:
            token = "self.ctx = ctx" if phase == "start" else "return self"
            entry.write_text(source.replace(token, "raise RuntimeError()"), encoding="utf-8")
        launched = observe_launches(monkeypatch)
        send, read = ManagedProcess.write, ManagedProcess.worker_line
        requests, replies = [], []

        async def write(process, message):
            if process is not old.process:
                identity, _, _ = json.loads(message)
                requests.append(identity)
                if phase == "changed":
                    entry.write_text(source + "\n# changed", encoding="utf-8")
            await send(process, message)

        async def receive(process):
            data = await read(process)
            if data and process is not old.process:
                identity, kind, result = json.loads(data)
                replies.append((identity, kind))
                if phase == "handshake":
                    result[2] = old.entry_digest
                    return frame(identity, kind, result)
                if phase == "late":
                    return frame([old.run, *identity[1:]], kind, result)
            return data

        monkeypatch.setattr(ManagedProcess, "write", write)
        monkeypatch.setattr(ManagedProcess, "worker_line", receive)
        result = await h.update_tool(CID, PACKAGE)
        (candidate,) = launched
        assert old.exited_cleanly and candidate.process.reaped(candidate.child)
        assert not candidate.ready and not result.available and not result.pending
        assert result.outcome == "failed" and result.write == "none"
        assert not h.registrations(CID, "tool")
        (identity,) = requests
        assert identity[0] == candidate.run and identity[2:] == ["start", None]
        assert replies == [(identity, "ok" if phase in {"handshake", "late"} else "failed")]
        if phase == "import":
            assert PACKAGE not in h.companion_state(CID).states
            assert h.plugin_reason(CID, PACKAGE, selected_only=True) == "start_failed"
            h.configure(CID, plugins={PACKAGE: {"enabled": False}})
            assert PACKAGE not in h.companion_state(CID).states
            assert h.plugin_reason(CID, PACKAGE, selected_only=True) is None
            assert not h.registrations(CID, "tool") and not result.available


async def test_unresponsive_candidate_allows_control_then_forces_cleanup(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        await enable(h, "echo-tool")
        stage(directory)
        entry = directory / "plugin.py"
        source = entry.read_text(encoding="utf-8").replace(
            "self.ctx = ctx", "await ctx.clock.sleep(20)"
        )
        entry.write_text(source, encoding="utf-8")
        launched = observe_launches(monkeypatch)
        update = asyncio.create_task(h.update_tool(CID, PACKAGE))
        try:
            await wait_for(lambda: (launched and launched[0].serving) or update.done())
            (candidate,) = launched
            assert old.exited_cleanly and candidate.identity[2] == "start"
            assert TOOL not in [reg.key for reg in h.registrations(CID, "tool")]
            call = ToolCall(tool="echo", call_id="control", arguments={"text": "available"})
            reply = await h.execute_tool(CID, call.tool, call, sample_invocation(), CancelToken())
            assert reply.content == "available" and not update.done()
        finally:
            await h.clock.advance_and_drain(10)
            await wait_for(update.done)
        result = await update
        assert result.outcome == "failed" and result.write == "none"
        assert not result.pending and not result.available
        assert not candidate.callbacks and candidate.process.reaped(candidate.child)
        assert h.clock.monotonic() == 10 and len(launched) == 1
