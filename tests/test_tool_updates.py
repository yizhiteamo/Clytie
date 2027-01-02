"""Host admission, lifecycle conflicts and publication of the offline tool."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from clytie.backup.runtime_capture import capture_online
from clytie.backup.source import SourceError
from clytie.kernel.delivery import OwnedFinalization
from clytie.plugin_host import updates
from clytie.plugin_host.isolated import ToolFailure
from clytie.plugin_host.locking import MetadataLockTimeout, OperationBusy, file_lock

from .host_helpers import ROOT, MockClock, PluginHost, plugin
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_isolated_calls import invoke_worker
from .test_isolated_tools import observe_echo, script, wait_for
from .test_kernel_service import new_record, setup
from .test_storage_agent_lifecycle import inbound, ready_runtime
from .tool_update_helpers import (
    PACKAGE,
    TOOL,
    install,
    lifecycle,
    recorded,
    running,
    runtime_home,
    select,
    stage,
)

CID = "companion_a"
KEY = (CID, PACKAGE)
pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


@pytest.mark.parametrize("pilot", [False, True])
def test_inactive_tool_plans_without_configuration(tmp_path, monkeypatch, pilot):
    install(tmp_path)
    if pilot:
        select(monkeypatch)
    host = PluginHost(ROOT, tmp_path, clock=MockClock())
    for configured in (False, True):
        if configured:
            host.configure(CID)
        for plan in (host.plan_disable, host.plan_uninstall):
            result = plan(*KEY)
            assert result.ok and result.steps == ()
            assert result.config_patch == {"plugins": {}}
            assert (CID in host.settings) is configured


async def test_inspection_is_read_only_and_consumed_plans_cannot_launch(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        before = recorded(h)
        path, entry = directory / "plugin.json", directory / "plugin.py"
        initial = entry.read_bytes()
        stage(directory)
        original, candidate = path.read_bytes(), entry.read_bytes()
        for field, value in (
            ("id", "unknown"),
            ("requires", {"sdk": ">=999"}),
            ("version", "1.0.0"),
            ("permissions", ["network"]),
            ("data", {"version": 2, "on_uninstall": "keep"}),
            ("config", {"type": "object", "additionalProperties": True}),
            ("backup", {"mode": "unsupported"}),
            ("conflicts", ["echo-tool"]),
        ):
            path.write_text(
                json.dumps(dict(json.loads(original), **{field: value})), encoding="utf-8"
            )
            assert (await h.update_tool(*KEY)).outcome == "rejected", field
        path.write_bytes(original)
        for invalid in (initial, b"import importlib", b"__import__('other')"):
            entry.write_bytes(invalid)
            assert (await h.update_tool(*KEY)).outcome == "rejected"
        entry.write_bytes(candidate)
        extra = directory / "extra.py"
        extra.write_bytes(b"")
        assert (await h.update_tool(*KEY)).outcome == "rejected"
        extra.rename(tmp_path / "aside.py")
        state = h.snapshots.state_path(*KEY)
        aside = state.with_name("aside")
        state.rename(aside)
        assert (await h.update_tool(*KEY)).outcome == "rejected" and not state.exists()
        aside.rename(state)
        journal = h.journals.path(*KEY)
        journal.write_bytes(b"{}")
        with h.operations.hold(CID, [PACKAGE], "recovery"), monkeypatch.context() as patch:
            patch.setattr(h.journals, "path", lambda *_: pytest.fail("unlocked inspection"))
            assert isinstance((await h.update_tool(*KEY)).error, OperationBusy)
        assert (await h.update_tool(*KEY)).outcome == "rejected" and journal.read_bytes() == b"{}"
        journal.rename(tmp_path / "aside.json")
        other = "other-tool"
        duplicate = dict(json.loads(original), id=other)
        collision = plugin(h.home, other, **duplicate)
        h.refresh()
        assert (await h.update_tool(*KEY)).outcome == "rejected"
        duplicate["contributes"]["tools"][0]["name"] = "other"
        duplicate["dependencies"] = {PACKAGE: {"version": ">=1", "optional": True}}
        collision.write_text(json.dumps(duplicate), encoding="utf-8")
        h.refresh()
        assert (await h.update_tool(*KEY)).outcome == "rejected"
        collision.rename(tmp_path / "aside-manifest.json")
        h.refresh()
        with monkeypatch.context() as patch:
            patch.setattr(old.runtime, "granted_permissions", frozenset({"network"}))
            assert (await h.update_tool(*KEY)).outcome == "rejected"
        with monkeypatch.context() as patch:
            patch.setitem(h.settings[CID]["plugins"][PACKAGE], "config", {"other": True})
            assert (await h.update_tool(*KEY)).outcome == "rejected"
        versions = h._versions_path(CID)
        raw = versions.read_bytes()
        for invalid in (
            b"{}",
            b'{"sample-tool":{"plugin_version":"1.2.0","data_version":1},' + raw[1:],
            raw.replace(b'"plugin_version":', b'"plugin_version":"1.2.0","plugin_version":'),
        ):
            versions.write_bytes(invalid)
            assert (await h.update_tool(*KEY)).outcome == "rejected"
            assert versions.read_bytes() == invalid and old.ready
        versions.write_bytes(raw)
        plan = h.plan_tool_update(*KEY)
        entry.write_bytes(candidate + b"\nraise RuntimeError()")
        assert (await h.apply_tool_update(plan)).outcome == "rejected"
        entry.write_bytes(candidate)
        assert (await h.apply_tool_update(plan)).outcome == "rejected"
        assert old.ready and recorded(h) == before and lifecycle(h) == ["plugin.enabled"]
        for version in ("2.0.0", "3.0.0"):
            stage(directory, version)
            result = await h.update_tool(*KEY)
            assert result.outcome == "published" and old.exited_cleanly
            old = h.runtimes[KEY].plugin
            assert old.ready and recorded(h)[PACKAGE]["plugin_version"] == version
            assert not h._accepted_tools and not h.operations.owners and not result.pending
        assert lifecycle(h).count("plugin.updated") == 2


async def test_entry_drift_after_exit_blocks_creation(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        stage(directory)
        stop = old.stop

        async def change_entry():
            await stop()
            assert old.exited_cleanly
            (directory / "plugin.py").write_bytes(b"raise RuntimeError()")

        monkeypatch.setattr(old, "stop", change_entry)
        plan = h.plan_tool_update(*KEY)
        result = await h.apply_tool_update(plan)
        assert (result.outcome, result.write) == ("failed", "none")
        assert not result.available and plan.candidate is None and not result.pending


@asynccontextmanager
async def record(h, tmp_path, reg=None):
    kernel, _, _ = setup(tmp_path, clock=h.clock)
    kernel.reactions.enabled = False
    owner = OwnedFinalization(kernel.delivery)
    try:
        _, inv, _ = await new_record(kernel)
        if reg is None:
            (reg,) = h.registrations(CID, "tool")

        async def call():
            return await invoke_worker(kernel, h, reg, inv, "work", finalization=owner)

        yield kernel, call, owner
    finally:
        owner.release()
        await kernel.bus.drain()
        kernel.ledger.close()


@pytest.mark.parametrize(
    "phase",
    ["idempotency_key", "find_invocation", "prepare", "claim_invocation", "finish_invocation"],
)
async def test_close_keeps_accepted_work_through_finalization(tmp_path, monkeypatch, phase):
    async with (
        running(tmp_path, monkeypatch) as (h, old, directory),
        record(h, tmp_path) as (kernel, call, owner),
    ):
        replies = observe_echo(old, monkeypatch)
        entered, release = asyncio.Event(), asyncio.Event()
        request, persist = old.request, owner.persist

        async def pause(name):
            if name == phase and not entered.is_set():
                entered.set()
                await release.wait()

        async def operation(name, *args):
            await pause(name)
            return await request(name, *args)

        async def write(function, *args, **kwargs):
            await pause(function.__name__)
            return await persist(function, *args, **kwargs)

        monkeypatch.setattr(old, "request", operation)
        monkeypatch.setattr(owner, "persist", write)
        first = asyncio.create_task(call())
        try:
            await wait_for(entered.is_set)
            if phase == "claim_invocation":
                winner = await call()
                assert winner.status == "ok"
            stage(directory)
            update = asyncio.create_task(h.update_tool(*KEY))
            await wait_for(lambda: h.tool_maintenance(*KEY))
            # Even an exact key hit cannot bypass admission after closure.
            assert (await call()).reason_code == "maintenance"
        finally:
            release.set()
        result = await first
        if phase == "claim_invocation":
            assert result["result"] == winner.model_dump(mode="json")
        else:
            assert result.content == "1.0.0:work"
        assert replies == ["idempotency_key", "prepare"] * (
            2 if phase == "claim_invocation" else 1
        ) + ["execute"]
        (row,) = kernel.ledger.rows("invocation")
        assert row["status"] == "ok" and not update.done() and not owner.released
        await kernel.seal(row["trace_id"], "ok")
        owner.release()
        await wait_for(update.done)
        assert (await update).outcome == "published" and old.exited_cleanly


@pytest.mark.parametrize(
    "action",
    [
        "before",
        "equal",
        "after",
        "withdraw",
        "cancel",
        "disable",
        "revoke",
        "shutdown",
        "conflict",
        "conflict_drift",
        "drift",
    ],
)
async def test_drain_has_one_owner_and_does_not_cancel_work(tmp_path, monkeypatch, action):
    async with (
        running(tmp_path, monkeypatch) as (h, old, directory),
        record(h, tmp_path) as (kernel, call, owner),
    ):
        assert (await call()).status == "ok"
        (row,) = kernel.ledger.rows("invocation")
        await kernel.seal(row["trace_id"], "ok")
        stage(directory)
        plan = h.plan_tool_update(*KEY)
        update = asyncio.create_task(h.apply_tool_update(plan))
        await wait_for(lambda: h.tool_maintenance(*KEY))
        if action in {"before", "equal", "after"}:
            h.clock.advance({"before": 29.999, "equal": 30, "after": 31}[action])
            owner.release()
        elif action == "withdraw":
            plan.withdraw()
        elif action == "cancel":
            update.cancel()
            with pytest.raises(asyncio.CancelledError):
                await update
            assert h.last_tool_update.outcome == "abandoned" and h.is_active(*KEY)
            assert not owner.released
            return
        elif action == "disable":
            assert (await h.apply(h.plan_disable(*KEY).plan_id))["stopped"] == [PACKAGE]
        elif action == "revoke":
            h.configure(CID, plugins={PACKAGE: {"enabled": False}})
        elif action == "shutdown":
            await h.close()
        elif action == "drift":
            await h._write_version(*KEY, {"plugin_version": "1.1.0", "data_version": 1})
            owner.release()
        else:
            assert (await h.update_tool(*KEY)).outcome == "rejected"
            assert (await h.apply(h.plan_enable(*KEY).plan_id))[
                "outcome"
            ] == "operation_in_progress"
            assert (await h.reconfigure(*KEY))["outcome"] == "operation_in_progress"
            if action == "conflict_drift":
                await h._write_version(*KEY, {"plugin_version": "1.1.0", "data_version": 1})
            with h.operations.hold(CID, [PACKAGE], "backup_online"), monkeypatch.context() as patch:
                patch.setattr(h.journals, "path", lambda *_: pytest.fail("unlocked inspection"))
                owner.release()
                await wait_for(update.done)
                assert isinstance((await update).error, OperationBusy)
                assert not h.registrations(CID, "tool")
            other = tmp_path / "fresh"
            other.mkdir()
            async with record(h, other, plan.registration) as (fresh, invoke, _):
                reply = await invoke()
                if action == "conflict":
                    assert reply.content == "1.0.0:work"
                    (claim,) = fresh.ledger.rows("invocation")
                    assert claim["trace_id"] != row["trace_id"]
                    await fresh.seal(claim["trace_id"], "ok")
                else:
                    assert reply.reason_code == "maintenance"
                    assert not fresh.ledger.rows("invocation") and not h.registrations(CID, "tool")
        await wait_for(update.done)
        result = await update
        if action == "before":
            assert result.outcome == "published" and old.exited_cleanly
        else:
            assert result.outcome == ("timed_out" if action in {"equal", "after"} else "abandoned")
            assert result.write == "none" and plan.candidate is None
            assert result.available == (
                action not in {"disable", "shutdown", "revoke", "drift", "conflict_drift"}
            )
            if action not in {"equal", "after", "conflict", "drift", "conflict_drift"}:
                assert not owner.released
        assert not h.tool_maintenance(*KEY) and not h.operations.owners


@asynccontextmanager
async def waiting_for_version(h):
    stage(h.home / "plugins" / PACKAGE)
    plan = h.plan_tool_update(*KEY)
    task = asyncio.create_task(h.apply_tool_update(plan))
    try:
        with file_lock(h._versions_path(CID).with_suffix(".lock"), {"operation": "version_record"}):
            await wait_for(
                lambda: task.done() or plan.candidate and plan.candidate.runtime.registrations
            )
            assert not task.done() and plan.candidate.ready
            yield task, plan.candidate
    finally:
        if not task.done():
            await h.clock.advance_and_drain(0.01)
            await wait_for(task.done)


@pytest.mark.parametrize("fault", ["timeout", "cancel", "exit", "shutdown", "data", "duplicate"])
async def test_private_worker_while_waiting_for_version(tmp_path, monkeypatch, fault):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        before = recorded(h)
        async with waiting_for_version(h) as (task, candidate):
            assert old.exited_cleanly and not h.registrations(CID)
            assert h.manifests[PACKAGE] is old.runtime.manifest and h.tool_maintenance(*KEY)
            assert recorded(h) == before and lifecycle(h) == ["plugin.enabled", "plugin.disabled"]
            with pytest.raises(ToolFailure):
                await h.invoke(
                    *KEY,
                    "tool",
                    TOOL,
                    method="prepare",
                    expected_tool=candidate.runtime.registrations[0],
                )
            versions = h._versions_path(CID)
            if fault == "data":
                (h.snapshots.state_path(*KEY) / "fixture.txt").write_bytes(b"fictional")
            elif fault == "duplicate":
                versions.write_bytes(b'{"sample-tool":{},' + versions.read_bytes()[1:])
            elif fault == "timeout":
                await h.clock.advance_and_drain(5)
            elif fault == "cancel":
                task.cancel()
            elif fault == "exit":
                candidate.child.kill()
                await wait_for(lambda: candidate.withdrawn.cancelled)
            else:
                await h.close()
            unchanged = versions.read_bytes()
            if fault not in {"data", "duplicate"}:
                await wait_for(task.done)
        assert versions.read_bytes() == unchanged
        result = h.last_tool_update
        if fault == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert result is await task
        if fault == "timeout":
            assert isinstance(result.error, MetadataLockTimeout) and result.outcome == "timed_out"
            assert h.runtimes[KEY].status == "disabled"
        else:
            assert result.outcome == "failed"
        assert candidate.process.reaped(candidate.child) and not result.pending
        assert not result.available and recorded(h) == before and result.write == "none"
        assert lifecycle(h) == ["plugin.enabled", "plugin.disabled"]


@pytest.mark.parametrize("fault", ["ack", "readback", "ambiguous", "revoke", "exit", "observer"])
async def test_version_record_does_not_publish_a_worker(tmp_path, monkeypatch, fault):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        stage(directory)
        plan = h.plan_tool_update(*KEY)
        write, emit = updates.atomic_write, h.emit
        observed = []

        def unreadable(*args):
            raise OSError("readback failed")

        def commit(*args, **kwargs):
            write(*args, **kwargs)
            if fault in {"ack", "readback", "ambiguous"}:
                if fault == "readback":
                    monkeypatch.setattr(updates, "atomic_read", unreadable)
                if fault == "ambiguous":
                    path = h._versions_path(CID)
                    path.write_bytes(b'{"sample-tool":{},' + path.read_bytes()[1:])
                raise OSError("acknowledgement lost")
            if fault == "revoke":
                h.configure(CID, plugins={PACKAGE: {"enabled": False}})
            if fault == "exit":
                plan.candidate.child.kill()

        async def observer(cid, event, payload):
            await emit(cid, event, payload)
            observed.append((event, h.is_active(*KEY), h.manifests[PACKAGE].data["version"]))
            if event == "plugin.updated":
                raise RuntimeError("interrupted notification")

        monkeypatch.setattr(h, "emit", observer)
        monkeypatch.setattr(updates, "atomic_write", commit)
        if fault == "exit":
            record_version = plan.record

            async def after_commit():
                await record_version()
                await plan.candidate.process.wait_exit()

            monkeypatch.setattr(plan, "record", after_commit)
        result = await h.apply_tool_update(plan)
        assert recorded(h)[PACKAGE] == {"plugin_version": "2.0.0", "data_version": 1}
        assert result.write == ("uncertain" if fault in {"readback", "ambiguous"} else "recorded")
        assert not result.pending and old.exited_cleanly
        assert observed[0] == ("plugin.disabled", False, "1.0.0")
        if fault == "observer":
            assert result.outcome == "published" and result.available
            assert observed[1:] == [
                ("plugin.updated", True, "2.0.0"),
                ("plugin.enabled", True, "2.0.0"),
            ]
            assert h.failures[-1]["point"] == "update_notification"
            plan.candidate.child.kill()
            await wait_for(lambda: plan.candidate.reaper is not None)
            await plan.candidate.join()
            assert not result.available and result.outcome == "published"
        else:
            assert result.outcome == "failed" and not result.available
            assert len(observed) == 1 and h.manifests[PACKAGE] is old.runtime.manifest
            assert plan.candidate.process.reaped(plan.candidate.child)
        assert (await h.apply_tool_update(plan)).outcome == "rejected"
        if fault == "exit":
            with monkeypatch.context() as restore:
                restore.setattr(updates, "atomic_write", write)
                restore.setattr(h, "emit", emit)
                enabled = await h.apply(h.plan_enable(*KEY).plan_id)
            assert enabled["enabled"] == [PACKAGE] and h.is_active(*KEY)
            assert h.manifests[PACKAGE].data["version"] == "2.0.0"
            assert h.runtimes[KEY].plugin is not plan.candidate


@pytest.mark.parametrize("migration", [False, True])
async def test_explicit_enable_rediscovers_stopped_tool(tmp_path, monkeypatch, migration):
    async with running(tmp_path, monkeypatch) as (h, old, directory):
        stage(directory)
        path = directory / "plugin.json"
        if migration:
            manifest = json.loads(path.read_bytes())
            manifest["data"] = {"version": 2, "on_uninstall": "keep"}
            path.write_text(json.dumps(manifest), encoding="utf-8")
        disable = h.plan_disable(*KEY)
        assert h.manifests[PACKAGE] is old.runtime.manifest
        assert (await h.apply(disable.plan_id))["stopped"] == [PACKAGE]
        assert old.exited_cleanly
        enable = h.plan_enable(*KEY)
        assert h.manifests[PACKAGE].data["version"] == "2.0.0"
        assert not h.registrations(CID) and recorded(h)[PACKAGE]["plugin_version"] == "1.0.0"
        result = await h.apply(enable.plan_id)
        if migration:
            assert result["failed"] == [PACKAGE] and not h.registrations(CID)
            assert h.companion_state(CID).states[PACKAGE]["status"] == "missing_migration"
            assert recorded(h)[PACKAGE]["plugin_version"] == "1.0.0"
        else:
            assert result["enabled"] == [PACKAGE] and h.is_active(*KEY)
            assert recorded(h)[PACKAGE]["plugin_version"] == "2.0.0"


async def test_capture_conflict_and_complete_publication(tmp_path, monkeypatch):
    select(monkeypatch)
    async with ready_runtime(tmp_path, home_factory=runtime_home) as rt:
        h = rt.host
        before = recorded(h)
        work = tmp_path / "capture"
        work.mkdir()
        async with waiting_for_version(h) as (task, candidate):
            assert not h.is_active(*KEY)
            h.refresh()
            message = inbound(rt)
            specs, text = await rt.agent.tools(message.conversation, message.message.sender)
            assert not specs and f"{TOOL}: model_no_tools" in text
            script(rt)
            specs, text = await rt.agent.tools(message.conversation, message.message.sender)
            assert TOOL not in {s.name for s in specs}
            assert f"{TOOL}: maintenance" in text and "echo: available" in text
            assert json.loads(candidate.runtime.manifest.path.read_bytes())["version"] == "2.0.0"
            assert h.manifests[PACKAGE].data["version"] == "1.0.0" and recorded(h) == before
            with pytest.raises(SourceError, match="capture_busy"):
                await capture_online(rt, work, "during")
        result = await task
        assert result.outcome == "published" and result.available
        assert recorded(h) == {**before, PACKAGE: {"plugin_version": "2.0.0", "data_version": 1}}
        assert (
            h.runtimes[KEY].plugin is candidate
            and h.manifests[PACKAGE] is candidate.runtime.manifest
        )
        assert lifecycle(h) == [
            "plugin.enabled",
            "plugin.disabled",
            "plugin.updated",
            "plugin.enabled",
        ]
        work = tmp_path / "complete"
        work.mkdir()
        snapshot = await capture_online(rt, work, "after")
        (target,) = [p for p in snapshot["plugins"] if p["id"] == PACKAGE]
        assert target["version"] == "2.0.0"
        assert json.loads((work / target["version_path"]).read_bytes()) == recorded(h)
        assert json.loads((work / target["manifest_path"]).read_bytes())["version"] == "2.0.0"
        other = tmp_path / "incomplete"
        other.mkdir()
        h._versions_path(CID).write_text(
            json.dumps({k: v for k, v in before.items() if k != PACKAGE}), encoding="utf-8"
        )
        partial = await capture_online(rt, other, "missing")
        assert {
            "component": f"plugin:{CID}:{PACKAGE}",
            "reason": "plugin_version_unverified",
        } in partial["missing"]
        assert all(row["id"] != PACKAGE for row in partial["plugins"])
