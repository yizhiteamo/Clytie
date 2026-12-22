"""单伴侣运行时：复用宿主、Agent 和账本，不重放旧任务。"""

import asyncio
import re
from copy import deepcopy
from functools import partial
from types import SimpleNamespace

from clytie.agent import Agent
from clytie.backup.coordination import run_sync
from clytie.config import load_home, repository_root, thaw
from clytie.kernel.ledger import EXEC_TERMINAL, INTENT_TERMINAL, LedgerError
from clytie.kernel.migration import LedgerRuntime
from clytie.kernel.service import Kernel
from clytie.memory.errors import MemoryStartupError
from clytie.plugin_host import PluginHost
from clytie.plugin_host.locking import OperationBusy
from clytie.plugin_host.processes import ManagedProcess
from clytie.plugin_host.support import HostLog, timed
from clytie.sdk import CancelToken, PluginUnavailable
from clytie.sdk.channel import channel_state
from clytie.sdk.context import ServiceUnavailable
from clytie.storage.owner import StorageBusy

from .catch_up import PlatformCatchUp
from .common import finish_shutdown, read
from .processes import ProcessBackend


class StartupBlocked(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def startup_reason(code):
    if code in {"auth_invalid", "quota_exhausted"}:
        return code
    return "required_plugin_failed" if code and code not in {"transient", "rate_limited"} else None


class Companion:
    def __init__(self, home, cid, clock, *, repo_root=None, host=None):
        self.home, self.cid, self.clock = home, cid, clock
        self.root = repo_root or repository_root()
        self.log = HostLog()
        process = SimpleNamespace(
            run=ProcessBackend(clock).run_in_directory,
            start=partial(ManagedProcess.start, clock=clock, log=self.log),
        )
        self.host = host or PluginHost(
            self.root, home, clock=clock, backends=lambda cid, pid: {"subprocess": process}
        )
        self.host.proactive_backends[cid] = (self._proactive_submit, self._proactive_result)
        self.host.feed_backends[cid] = (self._feed_submit, self._feed_result, self._feed_stats)
        self.runtime = LedgerRuntime(home, cid, clock, log=self.log)
        self.runtime.owner_managed = True
        self.web_maintenance = None
        self.storage_owner = None
        self.stop_finalization = None
        self._storage_close_stage = None
        self._last_close_counts = {}
        self.on_storage_close = None
        self._health_data = {
            "chats": {"running": 0, "queued": 0},
            "tasks": {"running": 0, "queued": 0},
            "inflight_tasks": 0,
            "sending": 0,
            "storage_observed_at": None,
        }
        self._memory_notices = set()
        self.agent = self.kernel = None
        self.adjust_setting = None
        self.channels, self.feeds = {}, []
        self.catch_up = {}
        self._inbound_failed = 0
        self._inbound_retrying = 0
        self._feeds_ended = 0
        self._notice_start_pending = False
        self.escalated = asyncio.Event()
        self.config = {}
        self._closing = None
        self.orphan = False
        self.report = None
        self.management_requests = set()
        self.management_tasks = set()
        self.management_journals = {}
        self.on_phase = lambda phase: None
        self.forward_safety_trip = None
        self.forward_model_route = None
        self.stop_requested = lambda: False

    async def _feed_submit(self, plugin_id, **options):
        if self.agent is None:
            raise ServiceUnavailable("companion_starting")
        return await self.agent.submit_feed(plugin_id=plugin_id, **options)

    async def _feed_result(self, plugin_id, trace_id):
        ledger = self.runtime.ledger
        if ledger is None:
            raise ServiceUnavailable("companion_starting")
        return await run_sync(ledger, ledger.feed_result, plugin_id, trace_id)

    async def _feed_stats(self):
        ledger = self.runtime.ledger
        if ledger is None:
            raise ServiceUnavailable("companion_starting")
        return await run_sync(ledger, ledger.feed_stats)

    async def _proactive_submit(self, plugin_id, conversation_id, **options):
        if self.agent is None:
            raise ServiceUnavailable("companion_starting")
        return await self.agent.submit(conversation_id, plugin_id=plugin_id, **options)

    async def _proactive_result(self, plugin_id, trace_id):
        # Plugins reconcile outstanding traces during start, after ledger recovery
        # and before the model and Agent have been assembled.
        ledger = self.runtime.ledger
        if ledger is None:
            raise ServiceUnavailable("companion_starting")
        return await run_sync(ledger, ledger.proactive_result, plugin_id, trace_id)

    async def start(self):
        try:
            return await self._start()
        except BaseException:
            await self.stop()
            raise

    async def _start(self):
        report = load_home(self.home, repo_root=self.root)
        from dataclasses import replace

        status = next((row for row in report.companions if row["id"] == self.cid), None)
        if (
            report.global_errors
            or not status
            or not status["valid"]
            or self.cid not in report.plugin_configs
        ):
            raise StartupBlocked("config_invalid")
        report = replace(
            report,
            errors=(),
            companions=(status,),
            plugin_configs={self.cid: report.plugin_configs[self.cid]},
        )
        self.report = report
        for notice in report.dialogue_notices:
            if notice["companion_id"] == self.cid and notice["code"] in {
                "tool_scope_role_unavailable",
                "audio_upload_undeclared",
                "video_upload_undeclared",
            }:
                self.log.warning(notice["code"], **notice)
        self.config = thaw(report.instance.get("supervisor", {}))
        config = thaw(report.plugin_configs[self.cid]["config"])
        feed = config.get("feed", {})
        if feed.get("share_to") and feed["visibility"] != "public":
            self.log.warning("share_not_public")
        self.on_phase("migrating")
        try:
            # Runtime atomically acquires the ledger lock against cleanup, then
            # releases the instance startup gate before any migration awaits.
            await self.runtime.open()
        except OperationBusy:
            raise StartupBlocked("lock_held") from None
        except LedgerError:
            raise StartupBlocked("migration_blocked") from None
        if self.stop_requested():
            return False
        from clytie.assets.maintenance import initialize
        from clytie.plugin_host.support import finish_cleanup

        try:
            active, cancelled = await finish_cleanup(
                asyncio.to_thread(initialize, self.host.asset_store, self.cid, config)
            )
            if cancelled:
                raise asyncio.CancelledError
        except (OSError, ValueError, OperationBusy):
            self.log.warning("web_cache_unavailable")
            raise StartupBlocked("migration_blocked") from None
        if not active:
            self.log.warning("web_cache_unavailable")
        self.host.configure_report(report)
        ledger = await self._open_storage()
        # 重启修正先于插件启动；状态回应仍由 Agent.start 初始化。
        interrupted = await run_sync(ledger, ledger.restart)
        self.on_phase("starting")
        if self.stop_requested():
            return False
        required = {config["model"]["plugin"], *(c["plugin"] for c in config["channels"])}
        selected = required | {
            pid for pid, v in config.get("plugins", {}).items() if v.get("enabled", True)
        }
        for pid in sorted(selected):
            if self.stop_requested():
                return False
            plan = self.host.plan_start(self.cid, pid)
            if not plan.ok:
                if pid in self.host._excluded:
                    self.host.states.setdefault(self.cid, {})[pid] = {"status": "uninstalled"}
                if pid in required:
                    raise StartupBlocked("required_plugin_failed")
                continue
            await self.host.apply(plan.plan_id)
            if not self.host.is_active(self.cid, pid) and pid in required:
                state = self.host.states.get(self.cid, {}).get(pid, {}).get("status")
                if state in {
                    "recovery_incomplete",
                    "migration_pending",
                    "migration_failed",
                    "state_missing",
                }:
                    raise StartupBlocked("migration_blocked")
                runtime = self.host.runtimes.get((self.cid, pid))
                reason = startup_reason(runtime.failure_code if runtime else None)
                if reason:
                    raise StartupBlocked(reason)
                raise RuntimeError("required_plugin_failed")
        if self.stop_requested():
            return False
        self.channels = {
            r.key: r.implementation for r in self.host.registrations(self.cid, "channel")
        }
        if feed := config.get("feed"):
            channel = self.channels.get(feed["account"])
            features = channel.features().feed if channel else None
            if (
                features is None
                or feed["visibility"] not in features.visibilities
                or not callable(getattr(channel, "post_feed", None))
                or not callable(getattr(channel, "delete_feed", None))
            ):
                raise StartupBlocked("config_invalid")
        self.kernel = Kernel(
            ledger,
            self.clock,
            self.channels,
            config=config,
            event_bus=self.host.event_bus,
            max_task_seconds=report.instance.get("limits", {}).get("max_task_seconds", 3600),
        )
        self.kernel.delivery.silenced = read(self.home / "supervisor/silence.json", {"on": False})[
            "on"
        ]
        try:
            self.agent = Agent(
                self.kernel,
                self.host,
                config,
                thaw(report.instance),
                self.home / "companions" / self.cid / "persona",
            )
        except PluginUnavailable as exc:
            raise StartupBlocked(exc.code) from None
        except OperationBusy:
            raise StartupBlocked("lock_held") from None
        except MemoryStartupError:
            raise StartupBlocked("migration_blocked") from None
        self.agent.forward_safety_trip = self.forward_safety_trip
        self.agent.forward_model_route = self.forward_model_route
        self.agent.adjust_setting = self.adjust_setting
        try:
            await self.agent.start(restore_outage=False)
        except PluginUnavailable as exc:
            raise StartupBlocked(exc.code) from None
        await self.kernel.reactions.restart(interrupted)
        for channel in self.channels.values():
            if self.stop_requested():
                return False
            self.kernel.delivery.silenced = read(
                self.home / "supervisor/silence.json", {"on": False}
            )["on"]
            try:
                await channel.connect()
            except PluginUnavailable as exc:
                reason = startup_reason(exc.code)
                if reason:
                    raise StartupBlocked(reason) from None
                raise
        if self.stop_requested():
            return False
        # Owner-presence admission for unregistered groups uses the connected channel.
        await self.agent.model_outage.restore()
        for binding, channel in self.channels.items():
            if config.get("catch_up", {}).get("enabled", True):
                plugin = next(
                    entry["plugin"] for entry in config["channels"] if entry["account"] == binding
                )
                recovery = PlatformCatchUp(self, binding, plugin, channel)
                self.catch_up[binding] = recovery
                recovery.observe()
                # Resolve which conversations need a hold before opening the
                # live feed on a platform without history. No settling delay.
                if recovery.failed_lookup is not None:
                    await recovery.failed_lookup
                recovery.track(recovery.watch())
            self.feeds.append(asyncio.create_task(self.consume(channel)))
        await self.refresh_health()
        self._notice_start_pending = self.agent.reply_notices.generated
        self._start_reply_notices_when_online()
        from clytie.assets.maintenance import WebMaintenance
        from clytie.config.assets import companion_dependencies

        def dependencies():
            return set(self.agent._appearance_assets()) | {
                r["asset_id"]
                for r in companion_dependencies(self.report, self.cid, self.host.manifests)
            }

        if active:
            store = self.host.asset_store
            job = WebMaintenance(store, ledger, self.cid, dependencies, self.log)
            store.reclaim_web = job.step
            self.web_maintenance = asyncio.create_task(job.maintain())
        return True

    def _start_reply_notices_when_online(self):
        if (
            self._notice_start_pending
            and not self._closing
            and not self.stop_requested()
            and any(channel_state(c).status == "online" for c in self.channels.values())
        ):
            self._notice_start_pending = False
            self.agent.track(self.agent.reply_notices.generate())

    async def consume(self, channel):
        try:
            async for event in channel.events():
                recovery = self.catch_up.get(event.channel_id)
                if recovery is not None:
                    recovery.observe()
                await self._receive_event(event)
        finally:
            if not self._closing and not self.stop_requested():
                self._feeds_ended += 1

    async def _receive_event(self, event, *, holding=None, historical=False):
        delay = 0
        try:
            while True:
                try:
                    current = holding
                    if current is None and not self._closing and event.message:
                        recovery = self.catch_up.get(event.channel_id)
                        if recovery:
                            current = await recovery.holding_for(event.conversation.conversation_id)
                    options = {}
                    if not historical and self.agent.voice.plugin:
                        options["feed_error"] = self._inbound_error
                    if current is not None and (historical or current.waiting):
                        await self.agent.receive(
                            event, holding=current, historical=historical, **options
                        )
                    else:
                        await self.agent.receive(event, **options)
                    return
                except StorageBusy:
                    if self._closing or self.stop_requested():
                        return
                    if not delay:
                        self._inbound_retrying += 1
                    delay = min(2 * delay, 30) if delay else 1
                    await self.clock.sleep(delay)
                    if self._closing or self.stop_requested():
                        return
                except Exception as exc:
                    self._inbound_error(exc)
                    return
        finally:
            if delay:
                self._inbound_retrying -= 1

    def _inbound_error(self, exc):
        self._inbound_failed += 1
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            code = "inbound_error"
        self.log.warning("inbound.receive_failed", error_type=type(exc).__name__, code=code)

    def health(self):
        if not self.kernel:
            return {}
        notices = set(self.agent.boundary.warnings) | self._memory_notices
        video = self.agent.video
        notices.update(video.cleanup_warnings)
        if video.fetcher and self.agent.config.get("plugins", {}).get(video.fetcher, {}).get(
            "enabled"
        ):
            if not self.host.is_active(self.cid, video.fetcher):
                notices.add("video_fetcher_unavailable")
        notices.update(self.agent.appearance_warnings)
        if any(
            state.get("reason") == "ffmpeg_unavailable" and pid != video.fetcher
            for pid, state in self.host.states.get(self.cid, {}).items()
        ):
            notices.add("video_reader_unavailable")
        if any(not c.channel.features().supports_history for c in self.catch_up.values()):
            notices.add("catch_up.unsupported")
        failed = sum(c.failed for c in self.catch_up.values())
        if failed:
            notices.add(f"catch_up.failed={failed}")
        for kind, count in (
            ("failed", self._inbound_failed),
            ("storage_busy", self._inbound_retrying),
            ("feed_ended", self._feeds_ended),
        ):
            if count:
                notices.add(f"inbound.{kind}={count}")
        if self._storage_close_stage:
            counts = self._storage_close_counts()
            notices.update(f"storage_close.{kind}={count}" for kind, count in counts.items())
            if counts != self._last_close_counts:
                if counts:
                    self.log.warning("storage.close_wait", **counts)
                self._last_close_counts = counts
        channel_plugins = {r.key: r.plugin_id for r in self.host.registrations(self.cid, "channel")}
        states = {}
        priority = {"unknown": 0, "online": 1, "connecting": 2, "offline": 3, "auth_invalid": 4}
        for key, channel in self.channels.items():
            state = (
                "auth_invalid"
                if self.kernel.delivery.channel_errors.get(key) == "auth_invalid"
                else channel_state(channel).status
            )
            pid = channel_plugins.get(key, key)
            if priority[state] >= priority[states.get(pid, "unknown")]:
                states[pid] = state
        status = dict(
            **deepcopy(self._health_data),
            channels=states,
            model=self.agent.model_health,
            model_outage=self.agent.model_outage.status(),
            model_routes=self.agent.routing.status(),
            admission=self.agent.admission.status(),
            safety_belt_config=dict(self.agent.safety_belt.settings),
            quota=(
                [
                    dict(
                        remaining_ratio=w.remaining_ratio,
                        resets_at=w.resets_at.isoformat() if w.resets_at else None,
                    )
                    for w in self.agent.protection.snapshot.windows
                ]
                if self.agent.protection.snapshot
                else "unknown"
            ),
            model_plugin=self.agent.model_health_plugin,
            silenced=self.kernel.delivery.silenced,
            warnings=sorted(
                notices
                | {
                    row.get("status", "plugin_unavailable")
                    for row in self.host.states.get(self.cid, {}).values()
                    if row.get("status") not in {"active", "disabled"}
                }
            ),
            quota_exhausted=self.agent.model_error_code == "quota_exhausted",
        )
        if self.agent.appearance_summary is not None:
            status["appearance_check"] = self.agent.appearance_summary
        return status

    async def silence(self, on):
        self.kernel.delivery.silenced = bool(on)
        if on:
            await run_sync(self.kernel.ledger, self._silence_pending)

    def session_ending(self):
        if self.kernel:
            self.kernel.delivery.session_ending = True

    async def stop(self, mode="cancel", *, orphan=False):
        if self.kernel:
            self.kernel.delivery.feed_config = None
        if orphan:
            self.orphan = True
            self.escalated.set()
            self.session_ending()
        if self._closing is None:
            self._closing = asyncio.create_task(self._stop(mode, orphan=orphan))

        async def join():
            return await asyncio.shield(self._closing)

        return await finish_shutdown(join())

    def cancel_management(self):
        for journal in tuple(self.management_journals.values()):
            journal.cancel()

    async def _stop_persist(self, function, *args, trace=None, **kwargs):
        ledger = self.kernel.ledger if self.kernel else self.runtime.ledger
        if trace is not None and self.kernel and trace in self.kernel.finalizations:
            return await self.kernel.persist(trace, function, *args, **kwargs)
        if self.stop_finalization is not None:
            return await self.stop_finalization.persist(ledger, function, *args, **kwargs)
        return await run_sync(ledger, function, *args, **kwargs)

    async def _stop(self, mode, *, orphan=False):
        if self.web_maintenance:
            self.host.asset_store.reclaim_web = None
            self.web_maintenance.cancel()
            await asyncio.gather(self.web_maintenance, return_exceptions=True)
            self.web_maintenance = None
        self.host.proactive_backends.pop(self.cid, None)
        self.host.feed_backends.pop(self.cid, None)
        if mode == "cancel" or self.escalated.is_set():
            self.cancel_management()
        if not self.agent:
            await self.host.event_bus.close()
            await self.host.close()
            await self._close_storage()
            return dict(state="stopped", stopped=[], not_stopped={}, reason=None)
        agent, kernel = self.agent, self.kernel
        agent.shutting_down = True
        agent.model_outage.stop()
        agent.feed_shares.stopping.set()
        for recovery in self.catch_up.values():
            await recovery.stop()
        self.host.plugin_models.pop(self.cid, None)
        for (cid, _), runtime in self.host.runtimes.items():
            if cid == self.cid:
                runtime.model_lifetime.cancel("shutdown")
        await agent.prewrites.stop()
        if orphan:
            kernel.delivery.session_ending = True
        for scheduler in self.host.schedulers.values():
            await scheduler.close()
        for row in await self._stop_persist(kernel.ledger.rows, "intent"):
            if (
                row["status"] not in INTENT_TERMINAL
                and row["status"] != "sending"
                and not kernel.delivery.group_started(row)
            ):
                code = (
                    row["error"]["code"]
                    if row["status"] == "retry_wait" and row["error"]
                    else "shutdown_before_send"
                )
                await self._stop_persist(
                    kernel.ledger.fail_intent, row["intent_id"], code, trace=row["trace_id"]
                )

        kernel.reactions.begin_stop()

        async def delivery_idle():
            while (kernel.delivery.active_tokens or kernel.delivery.workers) and not self.orphan:
                await self.clock.sleep(0.01)

        wait = self.config.get("stop", {}).get("delivery_wait_seconds", 30)
        if not self.orphan:
            try:
                await timed(delivery_idle(), self.clock, wait)
            except TimeoutError:
                pass
        drain = asyncio.create_task(agent.drain())
        if mode == "wait" and not self.escalated.is_set():
            escalation = asyncio.create_task(self.escalated.wait())
            try:
                await asyncio.wait({drain, escalation}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                escalation.cancel()
                await asyncio.gather(escalation, return_exceptions=True)
        if mode == "cancel" or self.escalated.is_set():
            agent.voice.stop()
            kernel.task_slots.stop_waiters()
            # The host owns this path; do not apply conversation visibility to shutdown.
            for record in await self._stop_persist(kernel.ledger.rows, "record"):
                if record["exec_status"] in EXEC_TERMINAL:
                    continue
                trace = record["trace_id"]
                token = kernel.tokens.setdefault(trace, CancelToken())
                token.cancel("cancelled")
                record = await self._stop_persist(self._mark_cancelled, trace, trace=trace)
                pending = kernel.queued.get(trace)
                if record["exec_status"] == "pending" and pending:
                    pending.cancel()
            try:
                await timed(
                    asyncio.shield(drain), self.clock, kernel.grace if not self.orphan else 0
                )
            except TimeoutError:
                for task in tuple(kernel.record_tasks.values()) + tuple(kernel.tasks.values()):
                    task.cancel()
            for record in await self._stop_persist(kernel.ledger.rows, "record"):
                if record["exec_status"] not in EXEC_TERMINAL:
                    await self._stop_persist(
                        self._mark_cancelled, record["trace_id"], trace=record["trace_id"]
                    )
                    await self._stop_persist(
                        kernel.ledger.seal,
                        record["trace_id"],
                        "cancelled",
                        error={"code": "cancelled", "message": ""},
                        trace=record["trace_id"],
                    )
        if not self.orphan:
            try:
                await timed(delivery_idle(), self.clock, wait)
            except TimeoutError:
                pass
        for row in await self._stop_persist(kernel.ledger.rows, "intent"):
            if row["status"] not in INTENT_TERMINAL and row["status"] != "sending":
                await self._stop_persist(
                    kernel.ledger.fail_intent,
                    row["intent_id"],
                    "shutdown_before_send",
                    trace=row["trace_id"],
                )
        jobs = tuple(self.host.memory_jobs.get(self.cid, ()))
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        remaining = tuple(agent.background)
        for task in remaining:
            task.cancel()
        # The parent enforces the overall deadline for uncooperative plugins.
        await asyncio.gather(*remaining, return_exceptions=True)
        if agent.model_outage.worker:
            await asyncio.gather(agent.model_outage.worker, return_exceptions=True)
        if not drain.done():
            drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        for task in self.feeds:
            task.cancel()
        await asyncio.gather(*self.feeds, return_exceptions=True)
        # Accepted management work must finish before plugin shutdown / database close.
        await asyncio.gather(*tuple(self.management_requests), return_exceptions=True)
        await asyncio.gather(*tuple(self.management_tasks), return_exceptions=True)
        if kernel.bus is not self.host.event_bus:
            await kernel.bus.close()
        await self.host.event_bus.close()
        result = await self.host.close()
        for channel in self.channels.values():
            try:
                await channel.close()
            except Exception:
                pass
        await self._close_storage()
        row = result.get(self.cid, {"stopped": [], "not_stopped": {}})
        row["not_stopped"] = {
            pid: value.get("error", value.get("outcome", "stop_failed"))
            if isinstance(value, dict)
            else value
            for pid, value in row["not_stopped"].items()
        }
        return dict(state="not_stopped" if row["not_stopped"] else "stopped", reason=None, **row)

    async def _open_storage(self):
        from clytie.api.management_journal import ManagementBusy, ManagementCancelled
        from clytie.storage.owner import StorageFailed, StorageOwner
        from clytie.storage.runtime import CompanionResources, bind_handles
        from clytie.storage.startup_recovery import recover_before_owner

        if self.cid in self.host.memory_resources:
            raise RuntimeError("runtime_memory_already_open")
        try:
            await recover_before_owner(self)
        except ManagementCancelled:
            raise asyncio.CancelledError from None
        except ManagementBusy:
            reason = (
                "management_recovery_blocked"
                if (self.home / "companions" / self.cid / "management/blocked.json").exists()
                else "lock_held"
            )
            raise StartupBlocked(reason) from None
        self.runtime.management_recovery_prepared = True
        if self.stop_requested():
            raise asyncio.CancelledError
        failure = {}
        opening = asyncio.create_task(
            StorageOwner.start(
                lambda: CompanionResources(self.host, self.runtime, failure),
                companion_id=self.cid,
                clock=self.clock,
                coordination_path=self.home / "companions" / self.cid / "backup-capture.lock",
            )
        )
        cancelled = False
        try:
            try:
                self.storage_owner = await asyncio.shield(opening)
            except asyncio.CancelledError:
                cancelled = True
                # 真实迁移/创建者未退出前不释放生命周期锁或遗弃资源。
                self.storage_owner = await asyncio.shield(opening)
        except StorageFailed:
            if failure.get("reason"):
                raise StartupBlocked(failure["reason"]) from None
            raise
        ledger = bind_handles(self.storage_owner, self.host, self.runtime)
        from clytie.storage.finalization import StopFinalization

        self.stop_finalization = StopFinalization(ledger)
        self.host.stop_finalizations[self.cid] = self.stop_finalization
        await self.runtime.attach_owned(ledger)
        if cancelled:
            raise asyncio.CancelledError
        return ledger

    def _storage_close_counts(self):
        sample = self.storage_owner.status()
        lifecycle = self.stop_finalization
        # The startup reservation belongs to finish() itself, not to an external executor.
        reserved = int(lifecycle is not None and not lifecycle.released)
        counts = {
            "finalizer": sample["finalizers"] - reserved,
            "capture": int(sample["capture_pending"]),
            "ordinary": sample["ordinary"],
            "stop_finalizer": int(bool(lifecycle and lifecycle.tasks)),
            "maintenance": int(
                self._storage_close_stage == "maintenance" and not self.runtime.maintenance.done()
            ),
        }
        return {kind: count for kind, count in counts.items() if count}

    async def _close_storage(self):
        if self.storage_owner is not None:
            # 未退出的插件仍可能持有停止回调责任；等待外层期限处理。
            if self.cid in self.host.memory_resources:
                return
            self._storage_close_stage = "finalizers"
            if self.on_storage_close is not None:
                await self.on_storage_close()
            if self.stop_finalization is not None:
                await self.stop_finalization.finish()
                self.host.stop_finalizations.pop(self.cid, None)
            if self.runtime.maintenance:
                self._storage_close_stage = "maintenance"
                task = self.runtime.maintenance
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.runtime.maintenance = None
            self._storage_close_stage = "owner"
            await self.storage_owner.close()
            self._storage_close_stage = None
            self.host.storage_owners.pop(self.cid, None)
        self.runtime.close()

    def _mark_cancelled(self, trace):
        with self.kernel.ledger.transaction():
            record = self.kernel.ledger.get("record", trace)
            if record.get("proactive") and not record.get("proactive_result"):
                record["proactive_result"] = "interrupted"
            record["cancelled"] = True
            self.kernel.ledger.put("record", trace, record)
            return record

    def _silence_pending(self):
        for row in self.kernel.ledger.rows("intent"):
            if row["status"] not in INTENT_TERMINAL and row["status"] != "sending":
                self.kernel.ledger.fail_intent(row["intent_id"], "silenced")

    def _read_health(self):
        counts = self.kernel.ledger.health_counts()
        counts["safety_belt"] = self.agent.safety_belt.read_status()
        counts["attention"] = self.agent.judgments.read_status()
        counts["plugin_model_usage"] = self.agent.plugin_models.read_status()
        notices = set()
        if self.report:
            from clytie.memory.status import notices as memory_notices

            notices.update(n["code"] for n in memory_notices(self.report, clock=self.clock))
        counts["storage_observed_at"] = self.clock.now().isoformat()
        return counts, notices

    async def refresh_health(self):
        from clytie.storage.owner import StorageFailed

        if not self.kernel:
            return
        self._start_reply_notices_when_online()
        try:
            counts, notices = await run_sync(self.kernel.ledger, self._read_health)
        except (StorageBusy, StorageFailed):
            return
        self._health_data, self._memory_notices = counts, notices
