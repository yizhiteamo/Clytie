"""按伴侣装配、计划启停、隔离分发和升级的插件宿主。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import sys
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import ModuleType, SimpleNamespace
from zoneinfo import ZoneInfo

from clytie.config import _default_config, _Reader, deep_merge, thaw
from clytie.config.permissions import (
    CONSENT_DESCRIPTIONS,
    approved_permissions,
    can_transcribe,
    can_watch_video,
    pending_permissions,
    permission_notice,
)
from clytie.sdk import AudioTooLong, CancelToken
from clytie.sdk.behavior import (
    Judge,
    ReactOnly,
    collect_context_sections,
    merge_attention,
    merge_before_attention,
    valid_after_generation,
    valid_before_send,
)
from clytie.sdk.types import (
    BusEvent,
    CompanionState,
    Denial,
    ModelRequest,
    ModelTurn,
    Receipt,
    TokenUsage,
    ToolResult,
)

from .context import BackendUnavailable, build_context
from .dependencies import DependencyError, resolve, stop_order
from .isolated import IsolatedPackage, ToolFailure
from .journal import Journals
from .locking import MetadataLockTimeout, OperationBusy, Operations, file_lock, process_identity
from .manifests import discover
from .memory import bind_scene, current_consolidator, current_scene, in_feed
from .migration import MigrationMixin
from .processes import ProcessPool
from .registry import assemble, transcriber_options, validate_result
from .snapshots import UpgradeSnapshots, atomic_write, canonical, contained, identifier
from .support import FileStorage, HostLog, finish_cleanup, json_copy, timed
from .updates import ToolUpdates

CORE_MODULES = frozenset(
    {
        "kernel",
        "agent",
        "memory",
        "persona",
        "boundary",
        "plugin-host",
        "plugin_host",
        "scheduler",
        "config",
        "assets",
        "supervisor",
        "api",
        "webui",
        "cli",
    }
)


class PluginFailure(RuntimeError):
    """内部故障值不包含可能携带私密正文的异常字符串。"""


class PlanStale(ValueError):
    pass


@dataclass(frozen=True)
class HostPlan:
    plan_id: str
    operation: str
    companion_id: str
    target: str
    steps: tuple[str, ...]
    errors: tuple[str, ...]
    fingerprint: str
    restore_cascaded: bool = False
    previously_cascaded: tuple[str, ...] = ()
    backup_support: dict = field(default_factory=dict)
    permission_requests: dict = field(default_factory=dict)
    config_patch: dict = field(default_factory=dict)
    approval_base: dict | None = None

    @property
    def ok(self):
        return not self.errors

    @property
    def appearance_readers(self):
        """Existing enable-plan clients can still display their appearance-specific preview."""
        return tuple(
            pid
            for pid, requested in self.permission_requests.items()
            if self.operation == "enable" and "appearance.read" in requested
        )


@dataclass
class Runtime:
    companion_id: str
    manifest: object
    storage: FileStorage
    priority: int
    plugin: object = None
    ctx: object = None
    registrations: tuple = ()
    status: str = "starting"
    module_name: str = ""
    calls: set = field(default_factory=set)
    feeds: set = field(default_factory=set)
    units: list = field(default_factory=list)
    failure_code: str | None = None
    stop_errors: list = field(default_factory=list)
    unit_role: str | None = None
    account_ref: str | None = None
    model_lifetime: CancelToken = field(default_factory=CancelToken)
    public_proxy: object = None
    owned_http: object = None
    owned_websocket: object = None
    processes: ProcessPool = field(default_factory=ProcessPool)
    granted_permissions: frozenset[str] = frozenset()
    _version_timeout: IsolatedPackage | None = field(default=None, repr=False, compare=False)
    reported_state: dict | None = None
    startup_reason: str | None = None
    startup_tasks: set = field(default_factory=set)
    cleaning_start: bool = False
    withdrawal: HostPlan | None = None

    async def startup_call(self, operation, clock):
        # A hook can outlive cancellation at its deadline. Keep its owner until it exits.
        task = asyncio.ensure_future(operation)
        self.startup_tasks.add(task)
        task.add_done_callback(self.startup_tasks.discard)
        return await timed(task, clock, 10, join_cancelled=isinstance(self.plugin, IsolatedPackage))

    @property
    def cleanup_pending(self):
        return (
            self.cleaning_start
            or any(not task.done() for task in self.startup_tasks)
            or isinstance(self.plugin, IsolatedPackage)
            and self.plugin.unsettled
        )


class PluginHost(MigrationMixin, ToolUpdates):
    failure_type = PluginFailure
    _offline_tools = frozenset()

    def __init__(self, repo_root, home, *, clock, backends=None, log=None, seed=0):
        self.repo_root, self.home = Path(repo_root).resolve(), Path(home).resolve()
        self.clock, self.log, self.seed = clock, log or HostLog(), seed
        from clytie.assets import AssetStore

        self.asset_store = AssetStore(self.home, self.clock)
        self.credentials = {}
        self.accounts = {}
        self.proactive_backends = {}
        self.feed_backends = {}
        self.upload_stores = {}

        def resolve_backends(cid, pid):
            bound = self.asset_store.bind(cid, pid)
            result = {
                "assets": bound,
                "asset_writer": bound,
                **(backends(cid, pid) if backends is not None else {}),
            }
            manifest = self.manifests.get(pid)
            if cid in self.feed_backends and "feed" not in result:
                submit, outcome, stats = self.feed_backends[cid]
                result["feed"] = SimpleNamespace(
                    submit=partial(submit, pid), result=partial(outcome, pid), stats=stats
                )
            if cid in self.proactive_backends and "proactive" not in result:
                submit, outcome = self.proactive_backends[cid]
                result["proactive"] = SimpleNamespace(
                    submit=partial(submit, pid), result=partial(outcome, pid)
                )
            permissions = set(manifest.data["permissions"]) if manifest else set()
            if pid in self._offline_tools and permissions & {"network", "network.public"}:
                from .http import HttpBackend

                if not callable(getattr(result.get("http"), "request", None)) or isinstance(
                    result["http"], HttpBackend
                ):
                    raise ToolFailure()
            if permissions & {"network", "network.public"} and "http" not in result:
                from .http import HttpBackend

                result["http"] = HttpBackend(
                    self.clock, self.log, public_only="network.public" in permissions
                )
            if manifest and "network" in manifest.data["permissions"] and "websocket" not in result:
                from .websocket import WebSocketBackend

                result["websocket"] = WebSocketBackend(self.clock, self.log)
            return result

        self.backends = resolve_backends
        self.memory_resources = {}
        self.storage_owners = {}
        self.stop_finalizations = {}
        self.memory_jobs = {}
        self.memory_config = {}
        self.manifests = discover(
            self.repo_root / "plugins", self.home / "plugins", repo_root=self.repo_root
        )
        self._excluded_file = contained(
            self.home, self.home / "plugins" / ".host" / "uninstalled.json"
        )
        self._excluded = (
            set(json.loads(self._excluded_file.read_text(encoding="utf-8")))
            if self._excluded_file.exists()
            else set()
        )
        self.manifests = {pid: m for pid, m in self.manifests.items() if pid not in self._excluded}
        self.runtimes = {}
        self._closing = False
        if self._update_target:
            self._accepted_tools = {}
            self._switch_failure = None
        self.settings, self.private_scenes, self.states = {}, {}, {}
        self.unit_configs, self.identities = {}, {}
        self.recollection_models = {}
        self.plugin_models = {}
        self.service_agents = {}
        self._image_fetchers = {}
        self.events, self.failures = [], []
        self.snapshots = UpgradeSnapshots(self.home, clock, self.log)
        self.operations = Operations(self.home, self.log, self.clock)
        self.journals = Journals(self.snapshots, self._version, self._write_version)
        self._plans, self._cascades, self._storages = {}, {}, {}
        self._queue, self._dispatching = deque(), False
        self._serial = 0
        from clytie.kernel.events import EventBus

        self.event_bus = EventBus(self.clock, self.log, self._event_subscribers)
        self.schedulers = {}
        self.timezone = getattr(getattr(self.clock, "local_tz", None), "key", "UTC")

    def uploads(self, cid):
        from .uploads import Uploads

        if cid not in self.upload_stores:
            self.upload_stores[cid] = Uploads(self.home, cid, self.clock)
        return self.upload_stores[cid]

    def material_image_fetcher(self, cid):
        from clytie.agent.vision import REFERENCE_ATTACHMENT_BYTES, ImageFetcher

        agent = self.service_agents.get(cid)
        if agent is not None:
            return agent.image_fetcher
        if cid not in self._image_fetchers:
            self._image_fetchers[cid] = ImageFetcher(self.clock, REFERENCE_ATTACHMENT_BYTES)
        return self._image_fetchers[cid]

    def configure(
        self,
        companion_id,
        *,
        plugins=None,
        instance_plugins=None,
        private_scenes=("owner_private",),
    ):
        identifier(companion_id)
        self.settings[companion_id] = json_copy(
            {"plugins": plugins or {}, "instance": instance_plugins or {}}
        )
        if self._tool_update and not self._tool_update.authorized():
            self._tool_update.withdraw()
        if self._update_target and not (plugins or {}).get(self._update_target, {}).get("enabled"):
            failed = self._switch_failure
            if failed and failed[:2] == (companion_id, self._update_target):
                _, _, previous, _ = failed
                self._switch_failure = None
                if previous is self.runtimes.get((companion_id, self._update_target)):
                    previous.startup_reason = None
                    previous.status = "disabled"
        self.private_scenes[companion_id] = tuple(private_scenes)

    def _settled_timeout(self, cid, pid, rt):
        w = rt._version_timeout
        return (
            pid == self._update_target
            and w is not None
            and rt.plugin is w
            and w.runtime is rt
            and w.host is self
            and rt.status == "disabled"
            and (rt.companion_id, rt.manifest.id) == (cid, pid)
            and not rt.registrations
            and w.exited_cleanly
            and not self._pending_update_worker()
        )

    def allows_video(self, companion_id, plugin_id):
        runtime = self.runtimes.get((companion_id, plugin_id))
        return bool(
            runtime
            and self.is_active(companion_id, plugin_id)
            and "video_reader" in runtime.manifest.data["contributes"]
            and can_watch_video(runtime.manifest.data["permissions"], runtime.granted_permissions)
        )

    def allows_transcription(self, companion_id, plugin_id):
        runtime = self.runtimes.get((companion_id, plugin_id))
        manifest = runtime.manifest if runtime else self.manifests.get(plugin_id)
        return manifest is not None and can_transcribe(
            manifest.data["permissions"], runtime.granted_permissions if runtime else ()
        )

    def is_active(self, companion_id, plugin_id, _seen=None):
        seen = set() if _seen is None else set(_seen)
        if plugin_id in seen:
            return False
        seen.add(plugin_id)
        runtime = self.runtimes.get((companion_id, plugin_id))
        return (
            runtime is not None
            and runtime.status == "active"
            and (plugin_id != self._update_target or self._tool_active(runtime))
            and all(
                self.is_active(companion_id, dep, seen)
                for dep, spec in runtime.manifest.data.get("dependencies", {}).items()
                if not dep.startswith("x-") and not spec.get("optional", False)
            )
        )

    def plugin_reason(self, cid, pid, *, selected_only=False, missing_status=None):
        """Project the current attempt without modifying the last SDK report."""
        runtime = self.runtimes.get((cid, pid))
        row = self.states.get(cid, {}).get(pid)
        if runtime:
            if runtime.withdrawal:
                return None
            if runtime.status == "start_failed":
                selected = self.settings.get(cid, {}).get("plugins", {}).get(pid, {})
                if (
                    selected_only
                    and runtime.startup_reason == "start_failed"
                    and not selected.get("enabled")
                ):
                    return None
                # A still owns the visible runtime, but only B can settle its failed start.
                failed = self._update_target and self._switch_failure
                if (
                    failed
                    and failed[:2] == (cid, pid)
                    and runtime.startup_reason == "start_failed"
                    and failed[2] is runtime
                    and failed[3].unsettled
                ):
                    return None
                return None if runtime.cleanup_pending else runtime.startup_reason
            # A late SDK report cannot supersede the current host's migration decision.
            if runtime.status in {
                "pending_migration",
                "missing_migration",
                "data_newer_than_code",
                "private_state_missing",
                "migration_failed",
                "recovery_incomplete",
            }:
                return runtime.status
            if runtime.status in {"disabled", "starting", "active", "stopping", "quiescing"}:
                row = runtime.reported_state
        status = row.get("status", missing_status) if row is not None else None
        return status if isinstance(status, str) and status != "start_failed" else None

    def plugin_warnings(self, cid, video_fetcher=None):
        warnings = set()
        rows = self.states.get(cid, {})
        for pid in rows.keys() | {pid for companion, pid in self.runtimes if companion == cid}:
            reason = self.plugin_reason(
                cid, pid, selected_only=True, missing_status="plugin_unavailable"
            )
            if reason and reason not in {"active", "disabled"}:
                warnings.add(reason)
            if reason == "unavailable" and pid != video_fetcher:
                runtime = self.runtimes.get((cid, pid))
                report = runtime.reported_state if runtime else rows.get(pid)
                if report and report.get("reason") == "ffmpeg_unavailable":
                    warnings.add("video_reader_unavailable")
        return warnings

    def configure_report(self, report):
        if not report.valid:
            from .manifests import ManifestError

            raise ManifestError(list(report.errors))
        from .identity import IdentityResolver

        self.timezone = report.instance["timezone"]
        self.clock.local_tz = ZoneInfo(self.timezone)
        self.credentials = thaw(report.instance.get("credentials", {}))
        self.accounts = thaw(report.instance.get("accounts", {}))
        for cid, result in report.plugin_configs.items():
            config = result["config"]
            self.asset_store.web_cache.configure(config.get("web_image_cache", {}))
            self.memory_config[cid] = (thaw(config), thaw(report.instance))
            self.configure(
                cid,
                plugins=thaw(config.get("plugins", {})),
                instance_plugins=thaw(report.instance.get("plugins", {})),
                private_scenes=config.get("memory", {}).get("private_scenes", ("owner_private",)),
            )
            for old_key in tuple(self.unit_configs):
                if old_key[0] == cid:
                    self.unit_configs.pop(old_key)
            from clytie.config.model_bindings import bindings

            for selection, unit, _ in bindings(config):
                account = {} if unit == "model" else {"account": unit}
                self.unit_configs.setdefault((cid, selection["plugin"]), []).append(
                    {"role": "model", **account, "config": result[unit]}
                )
            for index, channel in enumerate(config["channels"]):
                pid, ref = channel["plugin"], channel["account"]
                self.unit_configs.setdefault((cid, pid), []).append(
                    {
                        "role": "channel",
                        "config": result["channels"][index],
                        "account": ref,
                    }
                )
                self.identities[cid, pid, ref] = IdentityResolver(ref, pid, report.instance)

    def memory_store(self, companion_id, config=None, instance=None):
        if companion_id in self.memory_resources:
            return self.memory_resources[companion_id][0]
        from clytie.backup.coordination import companion_coordinator
        from clytie.memory.store import MemoryStore
        from clytie.memory.transfer import runtime_lock

        if config is None:
            config, instance = self.memory_config[companion_id]
        lock = runtime_lock(self.home, companion_id)
        lock.__enter__()
        try:
            store = MemoryStore(
                contained(
                    self.home,
                    self.home
                    / "companions"
                    / identifier(companion_id)
                    / "memory"
                    / "memory.sqlite3",
                ),
                clock=self.clock,
                config=config,
                instance=instance,
                coordination=companion_coordinator(self.home, companion_id, self.clock),
            )
        except BaseException as exc:
            lock.__exit__(None, None, None)
            import sqlite3

            from clytie.memory.errors import MemoryStartupError

            if isinstance(exc, sqlite3.DatabaseError):
                raise MemoryStartupError("memory structure unavailable") from exc
            raise
        from clytie.memory.migration import migrate

        try:
            migrate(store, self.home, companion_id, self.log)
            from clytie.memory.origins import track

            track(store)
        except BaseException:
            store.close()
            lock.__exit__(None, None, None)
            raise
        self.memory_resources[companion_id] = (store, lock)
        return store

    def _active(self, companion_id):
        return sorted(
            pid
            for (cid, pid), r in self.runtimes.items()
            if cid == companion_id and r.status == "active"
        )

    def backup_support(self, companion_id, plugin_id):
        """报告声明和可观察矛盾；不启动插件、不授予离线复制权限。"""
        manifest = self.manifests[plugin_id]
        mode = manifest.backup_mode
        reason = "snapshot_unsupported" if mode == "unsupported" else None
        if mode == "stateless":
            try:
                path = contained(
                    self.home,
                    self.home
                    / "companions"
                    / identifier(companion_id)
                    / "plugin-data"
                    / identifier(plugin_id),
                )
                if path.exists() and (not path.is_dir() or any(path.iterdir())):
                    reason = "stateless_has_data"
            except (OSError, ValueError):
                reason = "snapshot_unavailable"
        return {"mode": mode, "supported": reason is None, "reason": reason}

    def _metadata(self, companion_id, name):
        return contained(
            self.home,
            self.home / "companions" / identifier(companion_id) / "plugin-data" / "_host" / name,
        )

    def _history(self, companion_id):
        if companion_id not in self._cascades:
            file = self._metadata(companion_id, "cascades.json")
            self._cascades[companion_id] = (
                json.loads(file.read_text(encoding="utf-8")) if file.exists() else []
            )
        return self._cascades[companion_id]

    def _previous(self, companion_id, target):
        records = [r for r in self._history(companion_id) if r["target"] == target]
        if not records:
            return ()
        latest_file = self._metadata(companion_id, "last-disable.json")
        latest = json.loads(latest_file.read_bytes()) if latest_file.exists() else {}
        group = latest.get(target, records[-1]["operation"])
        return tuple(r["plugin"] for r in records if r["operation"] == group)

    def _fingerprint(self, companion_id):
        state = {
            "manifests": {pid: thaw(m.data) for pid, m in sorted(self.manifests.items())},
            "active": self._active(companion_id),
            "settings": self.settings.get(companion_id),
            "failed": sorted(
                pid
                for (cid, pid), r in self.runtimes.items()
                if cid == companion_id and r.status == "start_failed"
            ),
        }
        return hashlib.sha256(canonical(state)).hexdigest()

    def _required_by_selection(self, cid, target, *selections):
        # Include transitive requirements even if the intermediate plugin never started.
        pending = {
            pid
            for settings in selections
            for pid, entry in settings.items()
            if not pid.startswith("x-") and entry.get("enabled") is True
        }
        pending.update(pid for companion, pid in self.unit_configs if companion == cid)
        pending.update(
            pid
            for (companion, pid), runtime in self.runtimes.items()
            if companion == cid
            and runtime.status in {"starting", "active", "stopping", "quiescing"}
        )
        seen = set()
        while pending:
            pid = pending.pop()
            if pid in seen or pid == target:
                continue
            seen.add(pid)
            manifest = self.manifests.get(pid)
            if manifest is None:
                continue
            for dep, spec in manifest.data.get("dependencies", {}).items():
                if not dep.startswith("x-") and not spec.get("optional"):
                    if dep == target:
                        return True
                    pending.add(dep)
        return False

    def _withdrawal(self, cid, target, settings, steps, errors):
        runtime = self.runtimes.get((cid, target))
        configured = self.settings.get(cid, {}).get("plugins", {})
        selected = settings.get(target, {}).get("enabled") is True
        local = configured.get(target, {}).get("enabled")
        prior = runtime.withdrawal if runtime else None
        retry = (
            selected
            and local is False
            and prior
            and runtime.status == "disabled"
            and prior.approval_base is not None
            and prior.approval_base.get(target) == settings[target]
        )
        if selected != (local is True) and not retry:
            errors.append("selection changed; reconcile configuration before disabling")
            return False
        if not selected or not runtime:
            return False
        if (
            not retry
            and self.plugin_reason(cid, target) != "start_failed"
            and not self._settled_timeout(cid, target, runtime)
        ):
            return False
        if (
            steps
            or (cid, target) in self.unit_configs
            or self._required_by_selection(cid, target, settings, configured)
            or self._load_status(cid, self.manifests[target])[0]
        ):
            errors.append("cannot withdraw this plugin independently")
            return False
        return True

    def _plan(self, operation, companion_id, target, restore=False, approval_base=None):
        identifier(companion_id)
        fingerprint, errors, steps = self._fingerprint(companion_id), [], ()
        previous = self._previous(companion_id, target)
        if target in CORE_MODULES:
            errors.append("core_module: core modules cannot be disabled or uninstalled")
        elif target not in self.manifests:
            errors.append(f"missing plugin {target}; install it before retrying")
        elif operation == "approve":
            if not self.is_active(companion_id, target):
                errors.append("plugin must be enabled before approving permissions")
            else:
                steps = (target,)
        elif operation in {"enable", "start"}:
            requested = [target, *(previous if restore else ())]
            try:
                order = resolve(self.manifests, requested, active=self._active(companion_id)).order
                steps = tuple(pid for pid in order if not self.is_active(companion_id, pid))
                # 同一伴侣中同名服务/工具不能静默覆盖。
                names = set()
                for pid in order:
                    for category, field in (("service", "services"), ("tool", "tools")):
                        for item in self.manifests[pid].data["contributes"].get(field, ()):
                            key = (category, item["name"])
                            if key in names:
                                errors.append(f"conflicting {category}: {item['name']}")
                            names.add(key)
            except DependencyError as exc:
                errors.append(str(exc))
        else:
            if operation == "uninstall" and any(
                cid != companion_id and pid == target and runtime.status == "active"
                for (cid, pid), runtime in self.runtimes.items()
            ):
                errors.append("plugin active in another companion; confirm its disable plan first")
            active = self._active(companion_id)
            depths = {target: 0}
            for _ in range(len(active) + 1):
                changed = False
                for pid in active:
                    deps = self.runtimes[companion_id, pid].manifest.data.get("dependencies", {})
                    levels = [
                        depths[d] + 1
                        for d, s in deps.items()
                        if d in depths and not s.get("optional", False)
                    ]
                    if levels and max(levels) > depths.get(pid, -1):
                        depths[pid], changed = max(levels), True
                if not changed:
                    break
            else:
                errors.append("dependency cycle; refresh manifests before disabling")
            steps = tuple(
                sorted((pid for pid in depths if pid in active), key=lambda p: (-depths[p], p))
            )
        settings = (
            self.settings.get(companion_id, {}).get("plugins", {})
            if approval_base is None
            else approval_base
        )
        retry = None
        if operation in {"disable", "uninstall"} and not errors:
            runtime = self.runtimes.get((companion_id, target))
            pilot = target == self._update_target
            blocked = pilot and (
                self._pending_update_worker()
                or (
                    runtime
                    and runtime._version_timeout
                    and not runtime.withdrawal
                    and not self._settled_timeout(companion_id, target, runtime)
                )
            )
            if (
                blocked
                or self._closing
                or (
                    runtime
                    and runtime.status != "active"
                    and (runtime.cleanup_pending or runtime.status in {"starting", "stopping"})
                )
            ):
                errors.append("plugin cleanup or shutdown in progress")
                steps = ()
            elif (operation == "disable" or pilot) and target not in steps:
                if self._withdrawal(companion_id, target, settings, steps, errors):
                    steps = (target,)
                    if runtime.withdrawal:
                        retry = runtime.withdrawal.plan_id
                elif errors:
                    steps = ()
        patch, requests = {}, {}
        for pid in steps:
            setting = settings.get(pid, {"enabled": (companion_id, pid) in self.unit_configs})
            declared = self.manifests[pid].data["permissions"]
            if operation in {"enable", "approve"}:
                record = approved_permissions(setting)
                requested = CONSENT_DESCRIPTIONS.keys() & declared
                asked = requested - record if operation == "approve" else requested
                if asked:
                    requests[pid] = {p: CONSENT_DESCRIPTIONS[p] for p in sorted(asked)}
                if operation == "enable" or asked:
                    patch[pid] = {"approved_permissions": sorted(record | requested)}
                    if operation == "enable" or pid not in settings:
                        patch[pid]["enabled"] = True
            elif operation in {"disable", "uninstall"}:
                patch[pid] = {"enabled": False}
        if operation == "uninstall" and not errors and (target in settings or target in patch):
            patch[target] = {"enabled": False, "approved_permissions": None}
        payload = {
            "operation": operation,
            "companion": companion_id,
            "target": target,
            "restore": restore,
            "steps": steps,
            "errors": errors,
            "fingerprint": fingerprint,
            "previous": previous,
            "patch": patch,
            "approval_base": approval_base,
        }
        if retry:
            payload["retry"] = retry
        plan_id = hashlib.sha256(canonical(payload)).hexdigest()[:32]
        plan = HostPlan(
            plan_id,
            operation,
            companion_id,
            target,
            steps,
            tuple(errors),
            fingerprint,
            restore,
            previous,
            {pid: self.backup_support(companion_id, pid) for pid in steps},
            requests,
            {"plugins": patch},
            approval_base,
        )
        self._plans[plan_id] = plan
        return plan

    def plan_enable(self, companion_id, target, *, restore_cascaded=False, approval_base=None):
        self.refresh()
        return self._plan("enable", companion_id, target, restore_cascaded, approval_base)

    def plan_start(self, companion_id, target):
        """Load the selected plugins using only permissions already confirmed."""
        self.refresh()
        return self._plan("start", companion_id, target)

    def plan_approve(self, companion_id, target, *, approval_base=None):
        self.refresh()
        return self._plan("approve", companion_id, target, approval_base=approval_base)

    def plan_disable(self, companion_id, target, *, approval_base=None):
        self.refresh()
        return self._plan("disable", companion_id, target, approval_base=approval_base)

    def plan_uninstall(self, companion_id, target, *, approval_base=None):
        self.refresh()
        return self._plan("uninstall", companion_id, target, approval_base=approval_base)

    async def apply(self, plan_id, *, coordinated=False):
        plan = self._plans.get(plan_id)
        if plan is None:
            raise PlanStale("unknown operation plan")
        plugins = set(plan.steps) | {plan.target}
        if (
            self._tool_update
            and self._update_target in plugins
            and plan.operation not in {"disable", "uninstall"}
        ):
            return OperationBusy({"operation": "tool_update"}).result()
        try:
            with self.operations.hold(plan.companion_id, plugins, plan.operation):
                if coordinated:
                    return await self._apply_locked(plan_id)
                # Startup and direct host callers coordinate with daemon management.
                until = self.clock.monotonic() + 30
                while True:
                    lock = file_lock(
                        self.home / "plugins/.host/operations.lock",
                        {**process_identity(), "operation": plan.operation},
                    )
                    try:
                        lock.__enter__()
                    except OperationBusy:
                        if self.clock.monotonic() >= until:
                            raise
                        await self.clock.sleep(0.05)
                        continue
                    try:
                        return await self._apply_locked(plan_id)
                    finally:
                        lock.__exit__(None, None, None)
        except OperationBusy as exc:
            return exc.result(multiple=len(plugins) > 1)

    async def _apply_locked(self, plan_id):
        self.refresh()
        plan = self._plans.get(plan_id)
        if (
            plan is None
            or self._plan(
                plan.operation,
                plan.companion_id,
                plan.target,
                plan.restore_cascaded,
                plan.approval_base,
            ).plan_id
            != plan_id
        ):
            raise PlanStale("plan_stale: regenerate and confirm the plan")
        if not plan.ok:
            raise DependencyError("; ".join(plan.errors))
        planned = plan.config_patch["plugins"]
        if plan.operation == "approve":
            return {"patch": plan.config_patch, "restart_required": bool(planned)}
        enabled, stopped, failed = [], [], []
        settings = self.settings.setdefault(plan.companion_id, {}).setdefault("plugins", {})
        withdraw = (
            (
                plan.operation == "disable"
                or plan.operation == "uninstall"
                and plan.target == self._update_target
            )
            and plan.steps == (plan.target,)
            and plan.target not in self._active(plan.companion_id)
        )
        for pid in plan.steps:
            if plan.operation in {"enable", "start"}:
                if self.is_active(plan.companion_id, pid):
                    continue
                try:
                    started = await self._start(
                        plan.companion_id, self.manifests[pid], setting=planned.get(pid)
                    )
                except MetadataLockTimeout as exc:
                    exc.enabled = tuple(enabled)
                    exc.patch = {
                        "plugins": {item: planned[item] for item in enabled if item in planned}
                    }
                    raise
                if started:
                    enabled.append(pid)
                    if pid in planned:
                        settings.setdefault(pid, {}).update(planned[pid])
                else:
                    failed.append(pid)
            elif withdraw:
                # Replanning under the operation locks just verified this exact runtime.
                runtime = self.runtimes[plan.companion_id, pid]
                runtime.status = "disabled"
                runtime.withdrawal = plan
                if pid == self._update_target:
                    self._switch_failure = None
                settings[pid].update(planned[pid])
            else:
                reason = (
                    "cascade"
                    if pid != plan.target
                    else "uninstalled"
                    if plan.operation == "uninstall"
                    else "requested"
                )
                await self._stop(plan.companion_id, pid, reason)
                stopped.append(pid)
                settings.setdefault(pid, {}).update(planned[pid])
                if pid != plan.target:
                    record = {
                        "target": plan.target,
                        "plugin": pid,
                        "at": self.clock.now().isoformat(),
                        "operation": plan_id,
                    }
                    history = self._history(plan.companion_id)
                    history.append(record)
                    atomic_write(
                        self._metadata(plan.companion_id, "cascades.json"), canonical(history)
                    )
                    self.log.info("plugin.cascade_stopped", **record)
        if plan.operation in {"disable", "uninstall"}:
            latest_file = self._metadata(plan.companion_id, "last-disable.json")
            latest = json.loads(latest_file.read_bytes()) if latest_file.exists() else {}
            latest[plan.target] = plan_id
            atomic_write(latest_file, canonical(latest))
        if plan.operation == "uninstall":
            with file_lock(
                self._excluded_file.with_suffix(".lock"),
                {**process_identity(), "operation": "plugin_exclusions"},
            ):
                self._excluded = (
                    set(json.loads(self._excluded_file.read_bytes()))
                    if self._excluded_file.exists()
                    else set()
                )
                self._excluded.add(plan.target)
                atomic_write(self._excluded_file, canonical(sorted(self._excluded)))
            self.refresh()
            if plan.target in planned:
                settings.setdefault(plan.target, {}).update(planned[plan.target])
                settings[plan.target].pop("approved_permissions", None)
        return {
            "enabled": enabled,
            "stopped": stopped,
            "failed": failed,
            "patch": {
                "plugins": {
                    pid: change
                    for pid, change in planned.items()
                    if pid in enabled or plan.operation in {"disable", "uninstall"}
                }
            },
        }

    def _config(self, companion_id, manifest, override=None):
        settings = self.settings.get(companion_id, {})
        local = settings.get("plugins", {}).get(manifest.id, {})
        instance = settings.get("instance", {}).get(manifest.id, {})
        schema = thaw(manifest.data["config"])
        defaults, _ = _default_config(schema, manifest.path)
        result = deep_merge(
            defaults, instance.get("config", {}), local.get("config", {}), override or {}
        )
        reader = _Reader(self.repo_root)
        reader.validate(thaw(result), schema, manifest.path, ("config",))
        if reader.errors:
            from .manifests import ManifestError

            raise ManifestError(reader.errors)
        return result

    def _load_class(self, manifest):
        self._serial += 1
        return self._entry(manifest, self._serial)

    @staticmethod
    def _entry(manifest, serial, *, entry_digest=None):
        namespace = f"_clytie_plugin_{serial}_{hashlib.sha256(str(manifest.path).encode()).hexdigest()[:16]}"
        package = ModuleType(namespace)
        package.__path__ = [str(manifest.path.parent)]
        sys.modules[namespace] = package
        module_name, class_name = manifest.data["entry"].split(":")
        source = contained(
            manifest.path.parent,
            manifest.path.parent.joinpath(*module_name.split(".")).with_suffix(".py"),
        )
        module = ModuleType(namespace + "." + module_name)
        module.__file__, module.__package__ = str(source), namespace
        sys.modules[module.__name__] = module
        content = source.read_bytes()
        if entry_digest is not None and hashlib.sha256(content).hexdigest() != entry_digest:
            raise ValueError("entry digest changed")
        exec(compile(content, str(source), "exec"), module.__dict__)
        return getattr(module, class_name), namespace

    async def _start(
        self,
        companion_id,
        manifest,
        *,
        override=None,
        version_check=True,
        setting=None,
        restart_from=None,
    ):
        plugin_id = manifest.id
        self.operations.require(companion_id, plugin_id)
        key = companion_id, plugin_id
        isolated = plugin_id in self._offline_tools
        previous = self.runtimes.get(key)
        if previous and previous.cleanup_pending:
            return False
        if plugin_id == self._update_target and (
            not isolated
            or self._tool_closing
            or self._pending_update_worker()
            or (previous and previous.status == "active")
        ):
            return False
        if previous and isinstance(previous.plugin, IsolatedPackage):
            if previous.status == "quiescing":
                await self._stop(*key, reason="worker_exit")
        if plugin_id == self._update_target:
            self._switch_failure = None
        runtime = None
        recording_worker = None
        path = self.snapshots.state_path(*key)
        status, detail = self._before_load(companion_id, manifest.id)
        if status:
            return await self._blocked_start(companion_id, manifest, status, detail)
        failure_reason = None
        schedules_started = False
        try:
            for dependency, spec in manifest.data.get("dependencies", {}).items():
                if (
                    not dependency.startswith("x-")
                    and not spec.get("optional", False)
                    and not self.is_active(companion_id, dependency)
                ):
                    failure_reason = "dependency_unavailable"
                    self.states.setdefault(companion_id, {})[plugin_id] = {
                        "status": "dependency_unavailable",
                        "dependency": dependency,
                    }
                    raise ValueError("dependency_unavailable")
            version = self._version(companion_id, plugin_id)
            if version_check:
                status, detail = self._load_status(companion_id, manifest)
                if status:
                    return await self._blocked_start(companion_id, manifest, status, detail)
            if restart_from is not None:
                storage = FileStorage(path, self.clock, staged=True)
            else:
                storage = self._storages.setdefault(key, FileStorage(path, self.clock))
            priority = (
                self.settings.get(companion_id, {})
                .get("plugins", {})
                .get(plugin_id, {})
                .get("priority", manifest.priority)
            )
            runtime = Runtime(companion_id, manifest, storage, priority)
            if setting is None:
                configured = self.settings.get(companion_id, {}).get("plugins", {})
                setting = configured.get(plugin_id, {"enabled": key in self.unit_configs})
            declared = manifest.data["permissions"]
            pending = pending_permissions(setting, declared)
            runtime.granted_permissions = frozenset(declared) - pending
            for permission in sorted(pending):
                self.log.warning(
                    "plugin_permission_pending",
                    **permission_notice(companion_id, plugin_id, permission),
                )
            self.runtimes[key] = runtime
            failure_reason = "start_failed"
            if isolated and (restart_from is not None or key in self.unit_configs):
                raise ToolFailure()
            if restart_from is not None:
                # A config edit cannot grant permissions or load different plugin code.
                runtime.granted_permissions = restart_from.granted_permissions
                runtime.module_name = restart_from.module_name
                cls = type(restart_from.plugin)
                layouts = [{"role": None, "config": override}]
            else:
                if isolated:
                    check = (
                        self._offline_tools[plugin_id]
                        if isinstance(self._offline_tools, dict)
                        else None
                    )
                    cls = partial(IsolatedPackage, runtime, self.clock, self.log, check, self)
                    if plugin_id == self._update_target:
                        cls = partial(cls, entry_digest=self._initial_digest(runtime))
                else:
                    cls, runtime.module_name = self._load_class(manifest)
                if key in self.unit_configs:
                    layouts = self.unit_configs[key]
                else:
                    layouts = [
                        {"role": None, "config": self._config(companion_id, manifest, override)}
                    ]
            for index, layout in enumerate(layouts):
                unit = runtime if index == 0 else Runtime(companion_id, manifest, storage, priority)
                unit.granted_permissions = runtime.granted_permissions
                unit.processes = runtime.processes
                runtime.units.append(unit)
                unit.unit_role, unit.account_ref = layout["role"], layout.get("account")
                backends = dict(self.backends(*key))
                from .http import HttpBackend
                from .websocket import WebSocketBackend

                if isinstance(backends.get("websocket"), WebSocketBackend):
                    unit.owned_websocket = backends["websocket"]
                if isinstance(backends.get("http"), HttpBackend):
                    unit.owned_http = backends["http"]
                if "model.invoke" in manifest.data["permissions"] and "model" not in backends:
                    backends["model"] = SimpleNamespace(
                        generate=partial(self._plugin_generate, runtime)
                    )
                if "memory" not in backends and (
                    key[0] in self.memory_config or key[0] in self.memory_resources
                ):
                    backends["memory"] = self.memory_store(key[0])
                if (companion_id, plugin_id, unit.account_ref) in self.identities:
                    backends["identity"] = self.identities[
                        companion_id, plugin_id, unit.account_ref
                    ]
                config = (
                    layout["config"]
                    if restart_from is not None
                    else self._config(companion_id, manifest, layout["config"])
                )
                # Units share this attempt's report, never a successor's SDK row.
                unit.ctx = build_context(self, unit, config, backends, state_owner=runtime)
                unit.plugin = cls()
                with bind_scene():
                    await runtime.startup_call(unit.plugin.start(unit.ctx), self.clock)
            registrations = []
            for index, unit in enumerate(runtime.units):
                with bind_scene():
                    registrations.extend(
                        assemble(
                            unit,
                            role=unit.unit_role,
                            primary=index == 0,
                            tool_factory=unit.plugin.factory if isolated else None,
                        )
                    )
            if isolated and runtime.plugin.reaper:
                raise ToolFailure()
            failure_reason = None
            runtime.registrations = tuple(registrations)
            runtime.status = "active"
            if version_check:
                if plugin_id == self._update_target:
                    recording_worker = runtime.plugin
                await self._record_version(companion_id, manifest)
                recording_worker = None
                if version and version["plugin_version"] != manifest.data["version"]:
                    await self.emit(
                        companion_id,
                        "plugin.updated",
                        {
                            "plugin_id": plugin_id,
                            "from": version["plugin_version"],
                            "to": manifest.data["version"],
                        },
                    )
            schedules_started = True
            failure_reason = "start_failed"
            self._register_schedules(companion_id, runtime)
            failure_reason = None
            if restart_from is not None:
                storage._commit_start()
                self._storages[key] = storage
            await self.emit(
                companion_id,
                "plugin.enabled",
                {"plugin_id": plugin_id, "companion_id": companion_id},
            )
            return True
        except (Exception, asyncio.CancelledError) as exc:
            if runtime is None:
                runtime = Runtime(companion_id, manifest, None, manifest.priority)
                self.runtimes[key] = runtime

            from clytie.sdk import PluginUnavailable

            runtime.failure_code = exc.code if isinstance(exc, PluginUnavailable) else None
            metadata_timeout = isinstance(exc, MetadataLockTimeout)
            runtime.cleaning_start = True
            report = runtime.reported_state
            if report and report.get("status") == "unavailable":
                failure_reason = "unavailable"

            # Withdraw registrations before yielding to the scheduler or cleanup hooks.
            runtime.status = "disabled" if metadata_timeout else "start_failed"
            runtime.registrations = ()
            runtime.model_lifetime.cancel("start_failed")

            async def cleanup_start():
                try:
                    await cleanup_units()
                finally:
                    await runtime.processes.close()

            async def cleanup_units():
                scheduler = self.schedulers.get(companion_id)
                if scheduler and (schedules_started or restart_from is not None):
                    await scheduler.remove(plugin_id)
                for unit in reversed(runtime.units or [runtime]):
                    if unit.plugin is None:
                        if unit.public_proxy is not None:
                            await unit.public_proxy.close()
                        if unit.owned_http is not None:
                            await unit.owned_http.close()
                        if unit.owned_websocket is not None:
                            await unit.owned_websocket.close()
                        continue
                    try:
                        with bind_scene():
                            await runtime.startup_call(unit.plugin.stop(), self.clock)
                    except (Exception, asyncio.CancelledError) as cleanup_error:
                        self._failure(runtime, "start_cleanup", cleanup_error)
                    finally:
                        if unit.public_proxy is not None:
                            await unit.public_proxy.close()
                        if unit.owned_http is not None:
                            await unit.owned_http.close()
                        if unit.owned_websocket is not None:
                            await unit.owned_websocket.close()
                await self.emit(
                    companion_id,
                    "plugin.disabled",
                    {
                        "plugin_id": plugin_id,
                        "companion_id": companion_id,
                        "reason": "version_record_timeout" if metadata_timeout else "start_failed",
                    },
                )

            _, cancelled_during_cleanup = await finish_cleanup(cleanup_start())
            runtime.cleaning_start = False
            if (
                metadata_timeout
                and isinstance(recording_worker, IsolatedPackage)
                and self.runtimes.get(key) is runtime
                and runtime.plugin is recording_worker
                and runtime.status == "disabled"
                and not runtime.registrations
            ):
                # Bounded cleanup can return before the original child wait or reader.
                runtime._version_timeout = recording_worker
            self._failure(runtime, "start", exc)
            if cancelled_during_cleanup:
                raise asyncio.CancelledError
            if isinstance(exc, (asyncio.CancelledError, MetadataLockTimeout)):
                raise
            runtime.startup_reason = failure_reason
            return False

    async def _blocked_start(self, companion_id, manifest, status, detail):
        runtime = Runtime(companion_id, manifest, None, manifest.priority, status=status)
        self.runtimes[companion_id, manifest.id] = runtime
        self.states.setdefault(companion_id, {})[manifest.id] = {"status": status, "detail": detail}
        await self.emit(
            companion_id,
            "plugin.disabled",
            {
                "plugin_id": manifest.id,
                "companion_id": companion_id,
                "reason": status,
            },
        )
        return False

    def _failure(self, runtime, point, exc):
        failure = {
            "plugin_id": runtime.manifest.id,
            "companion_id": runtime.companion_id,
            "point": point,
            "exc_type": type(exc).__name__,
            "at": self.clock.now().isoformat(),
        }
        from clytie.sdk import PluginUnavailable

        if isinstance(exc, PluginUnavailable):
            failure["code"] = exc.code
            self.states.setdefault(runtime.companion_id, {}).setdefault(runtime.manifest.id, {})[
                "code"
            ] = exc.code
        self.failures.append(failure)
        if isinstance(exc, BackendUnavailable):
            failure["code"], failure["permission"] = "backend_unavailable", exc.permission
        self.log.error("plugin.failure", **failure)

    async def _stop(self, companion_id, plugin_id, reason="requested"):
        self.operations.require(companion_id, plugin_id)
        runtime = self.runtimes.get((companion_id, plugin_id))
        if runtime is None or runtime.status not in {"active", "quiescing"}:
            return
        if self._tool_update and runtime is self._tool_update.runtime and reason != "tool_update":
            self._tool_update.withdraw()
        _, cancelled = await finish_cleanup(self._stop_runtime(runtime, reason))
        if cancelled:
            raise asyncio.CancelledError

    async def _stop_runtime(self, runtime, reason):
        companion_id, plugin_id = runtime.companion_id, runtime.manifest.id
        runtime.model_lifetime.cancel("plugin_disabled")
        if companion_id in self.schedulers:
            await self.schedulers[companion_id].remove(plugin_id)
        runtime.stop_errors.clear()
        runtime.status = "stopping"
        if isinstance(runtime.plugin, IsolatedPackage):
            runtime.plugin.withdrawn.cancel("stopping")
        try:
            await self.emit(
                companion_id,
                "plugin.disabled",
                {"plugin_id": plugin_id, "companion_id": companion_id, "reason": reason},
            )
        except (Exception, asyncio.CancelledError) as exc:
            if plugin_id != self._update_target:
                raise
            self._failure(runtime, "withdraw_notification", exc)
            runtime.stop_errors.append(type(exc).__name__)
        try:
            # 入站流没有自然结束点，只取消宿主持有的本次取数操作。
            for task in tuple(runtime.feeds):
                task.cancel()
            try:
                if runtime.calls:
                    await timed(
                        asyncio.gather(*tuple(runtime.calls), return_exceptions=True),
                        self.clock,
                        10,
                    )
            except Exception as exc:
                self._failure(runtime, "drain", exc)
            finally:
                for task in tuple(runtime.calls):
                    task.cancel()
            for unit in reversed(runtime.units or [runtime]):
                try:
                    with bind_scene():
                        lifecycle = self.stop_finalizations.get(companion_id)
                        operation = unit.plugin.stop()
                        if lifecycle is not None:
                            operation = lifecycle.callback(operation)
                        await timed(
                            operation,
                            self.clock,
                            10,
                            join_cancelled=isinstance(unit.plugin, IsolatedPackage),
                        )
                except Exception as exc:
                    runtime.stop_errors.append(type(exc).__name__)
                    self._failure(runtime, "stop", exc)
        except Exception as exc:
            runtime.stop_errors.append(type(exc).__name__)
            self._failure(runtime, "stop", exc)
        finally:
            await runtime.processes.close()
            for unit in reversed(runtime.units or [runtime]):
                if unit.public_proxy is not None:
                    await unit.public_proxy.close()
                if unit.owned_http is not None:
                    await unit.owned_http.close()
                if unit.owned_websocket is not None:
                    await unit.owned_websocket.close()
            runtime.status, runtime.registrations = "disabled", ()

    async def _plugin_generate(self, runtime, req, cancel, *, purpose):
        from clytie.agent.plugin_models import error_turn

        from .invocations import current_frame

        runtime.model_lifetime.raise_if_cancelled()
        cid, pid = runtime.companion_id, runtime.manifest.id
        frame = current_frame(cid, pid)
        if frame is not None and frame.parent is not None:
            frame.check()
            if not isinstance(req, ModelRequest):
                return error_turn("invalid_request")
            req = req.model_copy(update={"trace_id": frame.call.trace_id})
            cancel = frame.call.cancel
        memory_model = self.recollection_models.get((cid, pid))
        if memory_model is not None and current_consolidator() == (cid, pid):
            return await memory_model.generate(req, cancel, purpose=purpose, scene=current_scene())
        models = self.plugin_models.get(cid)
        if models is None:
            return error_turn("model_unavailable")
        return await models.generate(pid, runtime.model_lifetime, req, cancel, purpose=purpose)

    def registrations(self, companion_id, point=None):
        return tuple(
            sorted(
                (
                    r
                    for (cid, _), runtime in self.runtimes.items()
                    if cid == companion_id and self.is_active(cid, runtime.manifest.id)
                    for r in runtime.registrations
                    if point is None or r.point == point
                ),
                # Stable sorting preserves each plugin's manifest order for works tabs.
                key=(lambda r: r.plugin_id)
                if point == "webui_panel"
                else (lambda r: (r.priority, r.plugin_id, r.key)),
            )
        )

    @staticmethod
    def matches(name, patterns):
        return any(name == p or (p.endswith(".*") and name.startswith(p[:-1])) for p in patterns)

    async def emit(self, companion_id, name, payload, source="core"):
        event = BusEvent(name=name, payload=payload, at=self.clock.now(), source=source)
        self.events.append(event)
        self.event_bus.publish(companion_id, event)

    def _event_subscribers(self, cid, event):
        for registration in self.registrations(cid, "event_subscriber"):
            if self.matches(event.name, registration.declaration["subscribe"]):

                async def call(emitted, reg=registration):
                    await self.invoke(cid, reg.plugin_id, "event_subscriber", reg.key, emitted)

                yield call

    def _register_schedules(self, cid, runtime):
        from clytie.kernel.scheduler import Scheduler

        if cid not in self.schedulers:
            self.schedulers[cid] = Scheduler(self.clock, self.log, self.timezone)
        scheduler = self.schedulers[cid]
        for registration in runtime.registrations:
            if registration.point != "schedule":
                continue

            async def on_tick(tick, cancel, reg=registration):
                await self.invoke(cid, reg.plugin_id, "schedule", reg.key, tick)

            scheduler.add(registration.plugin_id, thaw(registration.declaration), on_tick)

    async def invoke(
        self,
        companion_id,
        plugin_id,
        point,
        key,
        *args,
        method=None,
        scene="public_group",
        conversation_id=None,
        service_caller=None,
        image_frame=None,
        prepared_assets=None,
        expected_tool=None,
    ):
        from .invocations import dispatch

        runtime = self.runtimes.get((companion_id, plugin_id))
        registration = next(
            (
                r
                for r in self.registrations(companion_id, point)
                if r.plugin_id == plugin_id and r.key == key
            ),
            None,
        )
        if expected_tool is not None and registration is not expected_tool:
            raise ToolFailure()
        if plugin_id == self._update_target and not self._accepted(registration):
            raise ToolFailure()
        if registration is None or registration.implementation is None:
            raise PluginFailure("not_assembled")
        if point == "video_reader" and not self.allows_video(companion_id, plugin_id):
            raise PluginFailure("permission_denied")
        if point == "transcriber" and not self.allows_transcription(companion_id, plugin_id):
            raise PluginFailure("permission_denied")
        if point == "channel" and method == "events":
            return self._event_feed(runtime, registration)
        task = asyncio.create_task(
            dispatch(
                self,
                runtime,
                registration,
                point,
                args,
                method,
                scene,
                conversation_id,
                service_caller,
                image_frame,
                prepared_assets,
            )
        )
        runtime.calls.add(task)
        try:
            return await task
        finally:
            runtime.calls.discard(task)

    async def _invoke(
        self, runtime, registration, point, args, method, scene, conversation_id=None
    ):
        if point in {
            "schedule",
            "event_subscriber",
            "transcriber",
            "video_reader",
            "video_fetcher",
        } or (point == "service" and not registration.declaration.get("context")):
            scene = "public_group"
            conversation_id = None
        try:
            consolidator = (
                (runtime.companion_id, runtime.manifest.id)
                if point == "memory.consolidator" and method == "run"
                else None
            )
            with bind_scene(scene, conversation_id, consolidator=consolidator):
                function = (
                    getattr(registration.implementation, method)
                    if method
                    else registration.implementation
                )
                if point == "video_fetcher":
                    url, cancel, *options = args
                    kwargs = {"cancel": cancel}
                    if method == "fetch":
                        kwargs.update(
                            directory=options[0], max_seconds=options[1], max_bytes=options[2]
                        )
                    result = function(url, **kwargs)
                elif point == "video_reader":
                    video, cancel, *options = args
                    kwargs = {"cancel": cancel}
                    if method == "read":
                        kwargs.update(question=options[0], max_seconds=options[1])
                    result = function(video, **kwargs)
                elif point == "transcriber":
                    audio, *options = args
                    result = function(audio, **transcriber_options(runtime.manifest, *options))
                else:
                    if point == "tool" and method == "execute":
                        started = self.clock.monotonic()
                    result = function(*args)
                if (
                    point == "memory.importer"
                    and method == "detect"
                    and inspect.isawaitable(result)
                ):
                    if inspect.iscoroutine(result):
                        result.close()
                    elif isinstance(result, asyncio.Future):
                        result.cancel()
                    raise TypeError("importer detect must return bool synchronously")
                if point == "memory.importer" and method == "read":
                    from clytie.sdk.types import ImportCandidate

                    if not hasattr(result, "__aiter__"):
                        raise TypeError("importer read must return an async iterator")

                    async def collect():
                        rows = []
                        async for item in result:
                            args[1].raise_if_cancelled()
                            if not isinstance(item, ImportCandidate):
                                raise TypeError("invalid importer candidate")
                            rows.append(item)
                        return rows

                    result = await timed(collect(), self.clock, 30)
                elif inspect.isasyncgen(result):
                    result = [item async for item in result]
                elif inspect.isawaitable(result):
                    if point.startswith("behavior.") or point == "context_section":
                        result = await timed(
                            result, self.clock, registration.declaration.get("timeout_s", 2)
                        )
                    else:
                        result = await result
                result = validate_result(point, method, result)
                if point == "tool" and method == "execute":
                    if registration.declaration.get("light") and result.assets:
                        raise ValueError("light tools cannot return assets")
                    if result.material and result.material.images:
                        from .invocations import current_frame
                        from .material_images import verify_material

                        frame = current_frame(runtime.companion_id, runtime.manifest.id)
                        deadline = started + registration.declaration.get("timeout_s", 600)
                        result = await verify_material(self, runtime, frame, result, deadline)
                if isinstance(
                    result, ReactOnly
                ) and "message.react" not in runtime.manifest.data.get("permissions", ()):
                    raise ValueError("ReactOnly requires message.react permission")
                if point == "embedder" and (
                    len(result) != len(args[0])
                    or any(len(row) != registration.declaration["dimension"] for row in result)
                ):
                    raise TypeError("embedding shape does not match request and manifest")
                if point == "memory.reranker" and len(result) != len(args[1]):
                    raise TypeError("reranker shape does not match request")
                return result
        except ToolFailure:
            raise
        except Exception as exc:
            if point == "video_fetcher":
                from clytie.sdk import MediaTooLarge, PluginUnavailable

                if isinstance(exc, (PluginUnavailable, MediaTooLarge)):
                    raise
                if isinstance(exc, ValueError) and str(exc) in {
                    "no_video",
                    "needs_login",
                    "live",
                    "restricted",
                    "rejected",
                    "failed",
                }:
                    raise
                raise ValueError("failed") from None
            if point == "video_reader":
                from clytie.sdk import PluginUnavailable

                if isinstance(exc, PluginUnavailable):
                    raise
                if isinstance(exc, ValueError) and str(exc) in {"unreadable", "model_error"}:
                    raise
            if point == "transcriber" and isinstance(exc, AudioTooLong):
                raise
            self._failure(runtime, point, exc)
            if point.startswith("behavior."):
                phase = point.split(".", 1)[1]
                value = thaw(runtime.manifest.data.get("failure_default", {}).get(phase))
                fallback = validate_result(point, None, value)
                if isinstance(
                    fallback, ReactOnly
                ) and "message.react" not in runtime.manifest.data.get("permissions", ()):
                    self.log.warning(
                        "plugin.invalid_reaction_default", plugin_id=runtime.manifest.id
                    )
                    return None
                return fallback
            if point in {"context_section", "event_subscriber", "schedule"}:
                return None
            if point == "memory.retriever":
                return []
            if point == "model" and method == "quota":
                return "unknown"
            if point == "model" and method == "generate":
                from clytie.sdk import PluginUnavailable

                if isinstance(exc, PluginUnavailable):
                    return ModelTurn(
                        finish="error", usage={}, error={"code": exc.code, "message": ""}
                    )
                return ModelTurn(finish="error", usage=TokenUsage())
            if (point == "channel" and method in {"send", "react"}) or point == "notifier":
                intent_id = (
                    args[0].intent_id
                    if point == "channel"
                    else f"{runtime.ctx.random.getrandbits(128):032x}"
                )
                return Receipt(intent_id=intent_id, status="unknown", at=self.clock.now())
            raise PluginFailure(type(exc).__name__) from exc

    async def _event_feed(self, runtime, registration):
        from clytie.sdk.types import EventEnvelope

        feed = registration.implementation.events()

        async def take():
            with bind_scene():
                return await feed.__anext__()

        try:
            while runtime.status == "active":
                task = asyncio.create_task(take())
                runtime.calls.add(task)
                runtime.feeds.add(task)
                try:
                    event = await task
                except StopAsyncIteration:
                    return
                except asyncio.CancelledError:
                    if runtime.status != "active":
                        return
                    raise
                finally:
                    runtime.calls.discard(task)
                    runtime.feeds.discard(task)
                if not isinstance(event, EventEnvelope):
                    raise TypeError("channel yielded an invalid event")
                yield event
        except Exception as exc:
            self._failure(runtime, "channel.events", exc)
        finally:
            if hasattr(feed, "aclose"):
                await feed.aclose()

    async def behavior(
        self,
        companion_id,
        phase,
        input,
        *,
        mentioned=False,
        scene=None,
        judge_origin=None,
        resume_registration=None,
    ):
        point = "behavior." + phase
        event = input[0] if isinstance(input, tuple) else input
        scene = scene or getattr(getattr(event, "conversation", None), "scene", "public_group")
        if phase == "after_generation":
            scene = input.conversation.scene
        conversation_id = getattr(getattr(event, "conversation", None), "conversation_id", None)
        if phase == "before_send" and input:
            ids = {intent.conversation_id for intent in input}
            conversation_id = next(iter(ids)) if len(ids) == 1 else None
        opinions = []
        judges = []
        current = list(input) if phase == "before_send" else input
        for reg in self.registrations(companion_id, point):
            registration = (reg.plugin_id, reg.key)
            if resume_registration is not None and registration != resume_registration:
                continue
            supplied = list(current) if phase == "before_send" else current
            result = await self.invoke(
                companion_id,
                reg.plugin_id,
                point,
                reg.key,
                supplied,
                scene=scene,
                conversation_id=conversation_id,
            )
            if phase in {"after_generation", "before_send"}:
                check = valid_after_generation if phase == "after_generation" else valid_before_send
                if (
                    result is not None
                    and check(current, result)
                    and (phase != "before_send" or check(current, supplied))
                ):
                    current = result
                elif result is not None or (
                    phase == "before_send" and not check(current, supplied)
                ):
                    self.log.warning(
                        "plugin.invalid_form_change", plugin_id=reg.plugin_id, phase=phase
                    )
            else:
                if isinstance(result, Judge):
                    if resume_registration is not None:
                        self.log.warning("plugin.invalid_attention", plugin_id=reg.plugin_id)
                        result = None
                    else:
                        judges.append(registration)
                opinions.append((reg.priority, reg.plugin_id, result))
        conversation = getattr(event, "conversation", None)
        message = getattr(event, "message", None)
        owner_private = (
            conversation is not None
            and conversation.kind == "private"
            and message is not None
            and message.sender.role == "owner"
        )
        if phase == "before_attention":
            return merge_before_attention(opinions, owner_private=owner_private)
        if phase == "attention":
            merged = merge_attention(
                opinions,
                private=conversation is not None and conversation.kind == "private",
                mentioned=mentioned,
                owner_private=owner_private,
            )
            if isinstance(merged, Judge) and judge_origin is not None:
                judge_origin.append(judges[0])
            return merged
        return current if phase in {"after_generation", "before_send"} else None

    async def context_sections(
        self, companion_id, request, *, conversation_id=None, available_tools=()
    ):
        sections = []
        for reg in self.registrations(companion_id, "context_section"):
            required_tool = reg.declaration.get("when_tool")
            if in_feed() and not required_tool:
                continue
            if required_tool and required_tool not in available_tools:
                continue
            result = await self.invoke(
                companion_id,
                reg.plugin_id,
                reg.point,
                reg.key,
                request,
                scene=request.scene,
                conversation_id=conversation_id,
            )
            if result is not None:
                sections.append((result, reg.declaration["budget_chars"]))
        return collect_context_sections(sections, request.budget_chars)

    async def execute_tool(self, companion_id, name, call, inv, cancel):
        reg = next((r for r in self.registrations(companion_id, "tool") if r.key == name), None)
        if reg is None:
            return ToolResult(
                call_id=call.call_id, status="denied", content="tool unavailable", data={}
            )
        try:
            cancel.raise_if_cancelled()
            prepared_assets = {}
            expected = reg if reg.plugin_id in self._offline_tools else None
            plan = await self.invoke(
                companion_id,
                reg.plugin_id,
                "tool",
                name,
                call,
                inv,
                method="prepare",
                expected_tool=expected,
                prepared_assets=prepared_assets,
                scene=inv.conversation.scene,
                conversation_id=inv.conversation.conversation_id,
            )
            if isinstance(plan, Denial):
                return ToolResult(
                    call_id=call.call_id, status="denied", content=plan.message_for_model, data={}
                )
            result = await self.invoke(
                companion_id,
                reg.plugin_id,
                "tool",
                name,
                plan,
                inv,
                cancel,
                method="execute",
                expected_tool=expected,
                prepared_assets=prepared_assets,
                scene=inv.conversation.scene,
                conversation_id=inv.conversation.conversation_id,
            )
            if result.call_id != call.call_id:
                raise PluginFailure("wrong tool call id")
            return result
        except ToolFailure as exc:
            return exc.result(call.call_id)
        except asyncio.CancelledError:
            if not cancel.cancelled:
                raise
            error = (
                {"code": "deadline", "message": "deadline"} if cancel.reason == "deadline" else None
            )
            return ToolResult(
                call_id=call.call_id, status="cancelled", content="", data={}, error=error
            )
        except Exception:
            return ToolResult(
                call_id=call.call_id, status="error", content="plugin failed", data={}
            )

    def companion_state(self, companion_id):
        return CompanionState(companion_id=companion_id, states=self.states.get(companion_id, {}))

    async def apply_config(self, cid, pid, report):
        """Rebuild one unbound plugin using exactly the validated, saved layers."""
        if self._tool_update and pid == self._update_target:
            return OperationBusy({"operation": "tool_update"}).result()
        key = cid, pid
        if not report.valid or key in self.unit_configs or not self.is_active(cid, pid):
            return {"outcome": "rejected"}
        with self.operations.hold(cid, [pid], "reload"):
            self.refresh()
            current = self.runtimes[key]
            manifest = current.manifest
            if self.manifests.get(pid) != manifest or not manifest.data.get("hot_reload"):
                return {"outcome": "rejected"}
            values = report.plugin_configs[cid]
            local = values["config"]["plugins"][pid]
            if not local.get("enabled") or self._before_load(cid, pid)[0]:
                return {"outcome": "rejected"}
            new_config = values["plugins"][pid]
            previous_config = current.ctx.config
            await self._stop(cid, pid, "reconfigure")
            # stop() can save work completed since the last tick. Each start reads
            # that checkpoint and commits its own storage only after assembly.
            states = self.states.setdefault(cid, {})
            # A late SDK write from an older instance can differ from this one's report.
            previous_state = json_copy(states.get(pid))
            previous_report = json_copy(current.reported_state)
            if not await self._start(
                cid, manifest, override=new_config, version_check=False, restart_from=current
            ):
                if previous_state is None:
                    states.pop(pid, None)
                else:
                    states[pid] = previous_state
                restored = await self._start(
                    cid,
                    manifest,
                    override=previous_config,
                    version_check=False,
                    restart_from=current,
                )
                if restored and previous_report is not None:
                    # The reload lock still protects the runtime installed by this start.
                    recovered = self.runtimes[key]
                    if recovered.status == "active" and recovered.reported_state is None:
                        recovered.reported_state = previous_report
                return {"outcome": "rejected"}
            self.settings[cid]["plugins"][pid]["config"] = thaw(local.get("config", {}))
            self.settings[cid]["instance"][pid] = thaw(
                report.instance.get("plugins", {}).get(pid, {})
            )
            return {"outcome": "applied"}

    async def reconfigure(self, companion_id, plugin_id, config=None):
        if self._tool_update and plugin_id == self._update_target:
            return OperationBusy({"operation": "tool_update"}).result()
        try:
            with self.operations.hold(companion_id, [plugin_id], "reload"):
                return await self._reconfigure_locked(companion_id, plugin_id, config)
        except OperationBusy as exc:
            return exc.result()

    async def _reconfigure_locked(self, companion_id, plugin_id, config=None):
        self.refresh()
        manifest = self.manifests[plugin_id]
        try:
            resolve(self.manifests, [plugin_id], active=self._active(companion_id))
            if (companion_id, plugin_id) in self.unit_configs:
                if config is not None:
                    return {"outcome": "rejected", "reason": "validated_report_required"}
                for layout in self.unit_configs[companion_id, plugin_id]:
                    self._config(companion_id, manifest, layout["config"])
                merged = None
            else:
                merged = self._config(companion_id, manifest, config)
        except ValueError as exc:
            return {"outcome": "rejected", "issues": getattr(exc, "issues", ())}
        if not manifest.data.get("hot_reload", False):
            return {"outcome": "restart_required", "reason": "hot_reload_unsupported"}
        await self._stop(companion_id, plugin_id, "reconfigure")
        success = await self._start(companion_id, manifest, override=merged)
        return {
            "outcome": "applied" if success else "rejected",
            "reason": None if success else "start_failed",
        }

    def refresh(self):
        self._excluded = (
            set(json.loads(self._excluded_file.read_bytes()))
            if self._excluded_file.exists()
            else set()
        )
        # An external edit is not publication. Unrelated operations and disable
        # plans must still work even while the staged manifest is incomplete.
        target = self._update_target
        pinned = None
        if target and (
            self._tool_update
            or self._pending_update_worker()
            or any(
                pid == target
                and (
                    runtime.status in {"starting", "active", "stopping"}
                    or isinstance(runtime.plugin, IsolatedPackage)
                    and runtime.plugin.unsettled
                )
                for (_, pid), runtime in self.runtimes.items()
            )
        ):
            pinned = self.manifests.get(target)
        self.manifests = discover(
            self.repo_root / "plugins",
            self.home / "plugins",
            repo_root=self.repo_root,
            pinned=pinned,
        )
        self.manifests = {pid: m for pid, m in self.manifests.items() if pid not in self._excluded}

    def restore_available(self, plugin_id):
        """撤销装配排除标记；仅读取已由外部放置的包，不安装代码。"""
        available = discover(
            self.repo_root / "plugins", self.home / "plugins", repo_root=self.repo_root
        )
        if plugin_id not in available:
            raise ValueError("plugin code unavailable; update it externally")
        with file_lock(
            self._excluded_file.with_suffix(".lock"),
            {**process_identity(), "operation": "plugin_exclusions"},
        ):
            self._excluded = (
                set(json.loads(self._excluded_file.read_bytes()))
                if self._excluded_file.exists()
                else set()
            )
            self._excluded.discard(plugin_id)
            atomic_write(self._excluded_file, canonical(sorted(self._excluded)))
        self.refresh()
        return self.manifests[plugin_id]

    async def dispatch_tick(self, companion_id, plugin_id, schedule_id, tick):
        if tick.schedule_id != schedule_id:
            raise ValueError("tick does not match schedule id")
        return await self.invoke(companion_id, plugin_id, "schedule", schedule_id, tick)

    async def close(self):
        from clytie.supervisor.common import finish_shutdown

        self._closing = True
        self._shutdown_updates()
        return await finish_shutdown(self._close_all())

    def pending_workers(self, cid):
        if self._pending_update_worker() and self._cleanup_worker.runtime.companion_id == cid:
            yield self._update_target
        for (companion, pid), runtime in self.runtimes.items():
            if companion == cid and isinstance(runtime.plugin, IsolatedPackage):
                if runtime.plugin.unsettled:
                    yield pid

    async def _close_all(self):
        if self._tool_update:
            await self._tool_update.finished.wait()
        result = {}
        for store in self.upload_stores.values():
            await store.close()
        for cid in sorted(
            set(self.settings) | {key[0] for key in self.runtimes} | set(self.memory_resources)
        ):
            row = result[cid] = {"stopped": [], "not_stopped": {}}
            plugins = []
            try:
                plugins = sorted(
                    pid
                    for (companion, pid), runtime in self.runtimes.items()
                    if companion == cid
                    and runtime.status in {"active", "quiescing", "starting", "stopping"}
                )
                with self.operations.hold(cid, plugins, "shutdown"):
                    loaded = {pid: self.runtimes[cid, pid].manifest for pid in plugins}
                    for pid in stop_order(loaded):
                        try:
                            await self._stop(cid, pid, "shutdown")
                            errors = self.runtimes[cid, pid].stop_errors
                            if errors:
                                row["not_stopped"][pid] = {"error": errors[0]}
                            else:
                                row["stopped"].append(pid)
                        except (Exception, asyncio.CancelledError) as exc:
                            row["not_stopped"][pid] = {"error": type(exc).__name__}
            except (Exception, asyncio.CancelledError) as exc:
                reason = (
                    exc.result(multiple=len(plugins) > 1)
                    if isinstance(exc, OperationBusy)
                    else {"error": type(exc).__name__}
                )
                for pid in plugins:
                    if pid in row["stopped"]:
                        continue
                    # 停止清理可能完成后才传播取消；结果必须反映实际运行状态。
                    if self.runtimes[cid, pid].status == "disabled":
                        row["stopped"].append(pid)
                    else:
                        row["not_stopped"][pid] = reason.copy()
            # A failed start or stop can leave a worker awaiting confirmed exit.
            for pid in self.pending_workers(cid):
                row["not_stopped"].setdefault(pid, {"error": "worker_exit_pending"})
            if cid in self.memory_resources and not any(
                companion == cid
                and runtime.status in {"active", "quiescing", "starting", "stopping"}
                for (companion, _), runtime in self.runtimes.items()
            ):
                jobs = tuple(self.memory_jobs.pop(cid, ()))
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                store, lock = self.memory_resources.pop(cid)
                if cid not in self.storage_owners:
                    store.close()
                    lock.__exit__(None, None, None)
        return result
