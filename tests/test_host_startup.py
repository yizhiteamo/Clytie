"""Attempt-local startup outcomes and configuration-only disablement."""

import asyncio
from types import SimpleNamespace

import pytest

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.plugin_host import PlanStale

from .host_helpers import SOURCE, host, plugin
from .test_host_lifecycle import SERVICE, WORKER, pump

CID, PID = "companion_a", "worker"
SELECTED = {PID: {"enabled": True}}
PATCH = {"plugins": {PID: {"enabled": False}}}
READY = {"status": "ready"}
VIDEO = {"status": "unavailable", "reason": "ffmpeg_unavailable"}


async def start(h, cid=CID):
    return await h.apply(h.plan_start(cid, PID).plan_id)


async def test_failure_report_belongs_to_the_attempt_that_published_it(tmp_path):
    report = {"status": "unavailable", "reason": "ffmpeg_unavailable", "hint": "private"}
    source = SOURCE.replace(
        "self.ctx = ctx",
        f"self.ctx = ctx\n        await ctx.state.set({report!r})\n        raise ValueError",
    )
    path = plugin(tmp_path, PID, source).with_name("plugin.py")
    h = host(tmp_path)
    h.configure(CID, plugins=SELECTED)
    h.configure("companion_b", plugins=SELECTED)
    runtime = SimpleNamespace(host=h, cid=CID, clock=h.clock, home=tmp_path)

    async def reason(detail):
        rows = await companion_operation(runtime, "plugins", {"detail": detail})
        row = next(item for item in rows if item["id"] == PID)
        assert not row["enabled"] and "private" not in str(row)
        return row["reason"]

    await start(h)
    old = h.runtimes[CID, PID]
    first = h.states[CID][PID]
    await start(h)
    await start(h, "companion_b")
    assert first == h.states[CID][PID] == report and first is not h.states[CID][PID]
    assert await reason(True) == await reason(False) == "unavailable"
    assert not h.plan_disable(CID, PID).steps
    path.write_text(
        "from clytie.sdk import PluginUnavailable\nclass Plugin:\n"
        "    def __init__(self): raise PluginUnavailable('worker_missing')\n",
        encoding="utf-8",
    )
    await start(h)
    # Adding a code to the old SDK row does not make it the new constructor's report.
    assert h.companion_state(CID).states[PID] == {**report, "code": "worker_missing"}
    assert await reason(False) == await reason(True) == "start_failed"
    assert h.plugin_warnings(CID) == {"start_failed"}
    assert h.plugin_warnings("companion_b") == {"unavailable", "video_reader_unavailable"}
    await old.ctx.state.set(report)
    assert await reason(False) == "start_failed"
    assert h.companion_state(CID).states[PID] == report
    path.write_text(SOURCE, encoding="utf-8")
    assert (await start(h))["enabled"] == [PID]
    assert not h.plugin_warnings(CID) and h.plugin_reason(CID, PID) is None
    assert h.companion_state(CID).states[PID] == report
    await h.apply(h.plan_disable(CID, PID).plan_id)
    path.write_text("raise ImportError", encoding="utf-8")
    h.configure(CID, plugins=SELECTED)
    await start(h)
    assert h.plugin_warnings(CID) == {"start_failed"}
    assert h.plugin_reason("companion_b", PID) == "unavailable"
    await h.close()


@pytest.mark.parametrize(
    "delay,old,current",
    [
        pytest.param(1, READY, VIDEO, id="before-report"),
        pytest.param(3, READY, VIDEO, id="between-report-and-error"),
        pytest.param(5, READY, VIDEO, id="after-error"),
        pytest.param(5, VIDEO, {"status": "unavailable", "reason": "other"}, id="stale-warning"),
        pytest.param(3, VIDEO, None, id="no-current-report"),
    ],
)
async def test_late_stop_report_cannot_change_replacement_failure(tmp_path, delay, old, current):
    source = f"""import asyncio
class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        if ctx.config.get("replace"):
            await ctx.clock.sleep(2)
            report = {current!r}
            if report:
                await ctx.state.set(report)
            await ctx.clock.sleep(2)
            raise ValueError
    async def stop(self):
        if self.ctx.config.get("replace"):
            return
        try:
            await self.ctx.clock.sleep(20)
        except asyncio.CancelledError:
            await self.ctx.clock.sleep({delay})
            await self.ctx.state.set({old!r})
"""
    schema = {"type": "object", "properties": {"replace": {"type": "boolean"}}}
    plugin(tmp_path, PID, source, hot_reload=True, config=schema)
    h = host(tmp_path)
    h.configure(CID, plugins=SELECTED)
    assert (await start(h))["enabled"] == [PID]
    replacing = asyncio.create_task(h.reconfigure(CID, PID, {"replace": True}))
    try:
        # Stop times out at 10s. The replacement reports at 12s and fails at 14s.
        await h.clock.advance_and_drain(14)
        await pump(h.clock, replacing.done)
        assert (await replacing)["outcome"] == "rejected"
        reason = "unavailable" if current else "start_failed"
        warnings = {reason}
        if current == VIDEO:
            warnings.add("video_reader_unavailable")
        if delay == 5:
            assert h.companion_state(CID).states[PID] == current
            assert h.plugin_warnings(CID) == warnings
            await h.clock.advance_and_drain(1)
        reports = [e.payload["state"] for e in h.events if e.name == "companion.state_changed"]
        expected = [current] if current else []
        expected.insert(0 if delay == 1 else len(expected), old)
        assert reports == expected and h.companion_state(CID).states[PID] == expected[-1]
        assert h.plugin_reason(CID, PID) == reason and h.plugin_warnings(CID) == warnings
        plan = h.plan_disable(CID, PID)
        patch = {"plugins": {}} if current else PATCH
        assert plan.ok and plan.steps == (() if current else (PID,))
        assert plan.config_patch == patch
        result = await h.apply(plan.plan_id)
        assert result["patch"] == patch and not result["stopped"]
        assert h.settings[CID]["plugins"][PID]["enabled"] is bool(current)
    finally:
        await h.clock.advance_and_drain(1)
        await h.close()


async def test_withdrawal_removes_only_its_own_warning_and_keeps_the_sdk_snapshot(tmp_path):
    for pid in (PID, "other"):
        plugin(
            tmp_path,
            pid,
            SOURCE.replace(
                "self.ctx = ctx",
                """self.ctx = ctx
        await ctx.state.set({"status": "ready", "detail": "private"})
        raise RuntimeError""",
            ),
        )
    h = host(tmp_path)
    h.configure(CID, plugins={**SELECTED, "other": {"enabled": True}})
    await start(h)
    await h.apply(h.plan_start(CID, "other").plan_id)
    h.states[CID]["unrelated"] = {"status": "migration_failed"}
    h.states[CID]["unclassified"] = {"code": "fixture"}
    raw = h.companion_state(CID)
    other_warnings = {"migration_failed", "plugin_unavailable"}
    assert h.plugin_warnings(CID) == other_warnings | {"start_failed"}
    await h.apply(h.plan_disable(CID, PID).plan_id)
    assert h.plugin_reason(CID, PID) is None
    assert h.plugin_warnings(CID) == other_warnings | {"start_failed"}
    await h.apply(h.plan_disable(CID, "other").plan_id)
    assert h.plugin_warnings(CID) == other_warnings
    assert raw == h.companion_state(CID)
    await h.close()


async def test_failed_assembly_has_no_partial_service_and_no_stale_confirmation(tmp_path):
    services = SERVICE["services"]
    contributions = {
        "services": [*services, dict(services[0], name="other.call", handler="absent")]
    }
    source = WORKER + "\n    async def absent(self, method, args): return {}\n"
    path = plugin(tmp_path, PID, WORKER, contributes=contributions).with_name("plugin.py")
    h = host(tmp_path)
    h.configure(CID, plugins=SELECTED)
    assert (await start(h))["failed"] == [PID]
    assert not h.registrations(CID) and h.runtimes[CID, PID].plugin.stopped
    preview = h.plan_disable(CID, PID)
    assert preview.ok and preview.steps == (PID,) and preview.config_patch == PATCH
    path.write_text(source, encoding="utf-8")
    assert (await start(h))["enabled"] == [PID]
    assert len(h.registrations(CID, "service")) == 2
    with pytest.raises(PlanStale):
        await h.apply(preview.plan_id)
    assert (await h.apply(h.plan_disable(CID, PID).plan_id))["stopped"] == [PID]
    path.write_text(WORKER, encoding="utf-8")
    assert (await h.apply(h.plan_enable(CID, PID).plan_id))["failed"] == [PID]
    assert not h.registrations(CID) and not h.plan_disable(CID, PID).steps
    assert not h.settings[CID]["plugins"][PID]["enabled"]
    await h.close()


async def test_withdrawal_rechecks_selection_bindings_and_required_dependents(tmp_path):
    plugin(tmp_path, PID, "raise ImportError")
    plugin(tmp_path, "middle", dependencies={PID: {"version": ">=1"}})
    plugin(tmp_path, "leaf", dependencies={"middle": {"version": ">=1"}})
    plugin(tmp_path, "optional", dependencies={PID: {"version": ">=1", "optional": True}})
    h = host(tmp_path)
    h.configure(CID, plugins={**SELECTED, "optional": {"enabled": True}})
    await start(h)
    plan = h.plan_disable(CID, PID)
    assert plan.ok and plan.steps == (PID,) and not plan.permission_requests
    runtime = SimpleNamespace(host=h, clock=h.clock, home=tmp_path, cid="companion_b")
    with pytest.raises(APIError, match="plan_stale"):
        await companion_operation(runtime, "plugins/apply", {"plan_id": plan.plan_id})
    runtime.cid, runtime.stop_requested = CID, lambda: True
    with pytest.raises(APIError, match="companion_busy"):
        await companion_operation(runtime, "plugins/apply", {"plan_id": plan.plan_id})
    empty = h.plan_disable(CID, PID, approval_base={})
    assert not empty.steps and empty.config_patch == {"plugins": {}}
    assert not h.plan_disable(CID, PID, approval_base={**SELECTED, "leaf": {"enabled": True}}).ok
    h.unit_configs[CID, PID] = [{"role": "channel"}]
    with pytest.raises(PlanStale):
        await h.apply(plan.plan_id)
    del h.unit_configs[CID, PID]
    with h.operations.hold(CID, [PID], "reload"):
        assert (await h.apply(plan.plan_id))["outcome"] == "operation_in_progress"
    assert h.settings[CID]["plugins"][PID]["enabled"]
    events = list(h.events)
    result = await h.apply(h.plan_disable(CID, PID).plan_id)
    assert result == {"patch": PATCH, "stopped": [], "failed": [], "enabled": []}
    assert h.events == events and not h.plugin_warnings(CID)
    assert not h.plan_disable(CID, PID).steps
    assert not h.plan_disable(CID, PID, approval_base=SELECTED).ok
    await h.close()


async def test_start_cleanup_outliving_its_timeout_blocks_withdrawal(tmp_path):
    source = """import asyncio
class Plugin:
    async def start(self, ctx):
        self.waiting, self.release = asyncio.Event(), asyncio.Event()
        raise ValueError
    async def stop(self):
        self.waiting.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self.release.wait()
"""
    plugin(tmp_path, PID, source)
    h = host(tmp_path)
    h.configure(CID, plugins=SELECTED)
    starting = asyncio.create_task(start(h))
    await pump(h.clock, lambda: (CID, PID) in h.runtimes)
    instance = h.runtimes[CID, PID].plugin
    await instance.waiting.wait()
    try:
        h.clock.advance(10)
        assert (await starting)["failed"] == [PID]
        assert not h.plan_disable(CID, PID).ok and not h.plan_uninstall(CID, PID).ok
        assert not h.plugin_warnings(CID)
    finally:
        instance.release.set()
    await pump(h.clock, lambda: h.plugin_reason(CID, PID) == "start_failed")
    plan = h.plan_disable(CID, PID)
    assert plan.steps == (PID,)
    await h.close()
    with pytest.raises(PlanStale):
        await h.apply(plan.plan_id)
    assert h.settings[CID]["plugins"][PID]["enabled"]
