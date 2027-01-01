"""Single-host, explicitly selected offline updates of one resident tool."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
from dataclasses import dataclass, field

from clytie.config import thaw

from .context import build_context
from .isolated import IsolatedPackage, _current
from .locking import MetadataLockTimeout, OperationBusy
from .manifests import read_manifest
from .memory import bind_scene
from .registry import assemble
from .snapshots import atomic_read, atomic_write, canonical, contained
from .support import finish_cleanup, timed


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def version_entry(manifest):
    return {
        "plugin_version": manifest.data["version"],
        "data_version": manifest.data.get("data", {}).get("version", 1),
    }


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "ambiguous_object")
    return result


def source(host, manifest, *, checked=None):
    """Only trusted, self-contained fixture code. This is not a Python sandbox."""
    pid = manifest.id
    directory = contained(host.home, host.home / "plugins" / pid)
    require(
        directory / "plugin.json" == manifest.path
        and not (host.repo_root / "plugins" / pid).exists()
        and {p.name for p in directory.iterdir()} == {"plugin.json", "plugin.py"},
        "ambiguous_source",
    )
    entry = directory / "plugin.py"
    for path in (manifest.path, entry):
        require(contained(directory, path).is_file() and path.stat().st_nlink == 1, "shared_source")
    raw = manifest.path.read_bytes()
    content = entry.read_bytes()
    digests = hashlib.sha256(raw).digest(), hashlib.sha256(content).hexdigest()
    if checked is not None:
        # Rechecks compare the original inspected bytes, without parsing
        # unapproved replacements or repeating the AST walk under a lock.
        require(digests == checked, "source_changed")
        return digests
    data = json.loads(raw, object_pairs_hook=unique_fields)
    require(canonical(data) == canonical(thaw(manifest.data)), "manifest_changed")
    contributions = data["contributes"]
    require(
        data["category"] == "tool"
        and data["entry"].split(":")[0] == "plugin"
        and manifest.backup_mode == "stateless"
        and not data["permissions"]
        and not data.get("dependencies")
        and not data.get("conflicts")
        and set(contributions) == {"tools"}
        and len(contributions["tools"]) == 1
        and not contributions["tools"][0].get("light")
        and str(manifest.version) == data["version"]
        and manifest.version.local is None,
        "ineligible_tool",
    )
    for node in ast.walk(ast.parse(content)):
        if isinstance(node, ast.ImportFrom):
            require(
                not node.level and (node.module or "").split(".")[:2] == ["clytie", "sdk"],
                "unsupported_import",
            )
        elif isinstance(node, ast.Import):
            require(
                all(n.name.split(".")[:2] == ["clytie", "sdk"] for n in node.names),
                "unsupported_import",
            )
        elif isinstance(node, ast.Name):
            require(node.id not in {"__import__", "exec", "eval", "open"}, "dynamic_source")
    return digests


@dataclass
class UpdateResult:
    host: object = field(repr=False)
    cid: str
    pid: str
    outcome: str = "rejected"
    write: str = "none"
    error: BaseException | None = field(default=None, repr=False)

    @property
    def pending(self):
        return self.pid in self.host.pending_workers(self.cid) and not self.host.is_active(
            self.cid, self.pid
        )

    @property
    def available(self):
        return (
            not self.host._tool_closing
            and self.host.is_active(self.cid, self.pid)
            and not self.host.tool_maintenance(self.cid, self.pid)
        )


class ToolUpdate:
    """One plan owns admission only. The record executor owns every business lease."""

    def __init__(self, host, cid, pid):
        self.host, self.cid, self.pid = host, cid, pid
        self.result = UpdateResult(host, cid, pid)
        self.runtime = runtime = host.runtimes[cid, pid]
        self.original = runtime.manifest
        self.worker = runtime.plugin
        (self.registration,) = (r for r in runtime.registrations if r.point == "tool")
        self.before = version_entry(self.original)
        path = contained(host.home, self.original.path)
        self.manifest = read_manifest(path, repo_root=host.repo_root)
        self.digests = source(host, self.manifest)
        require(
            self.manifest.version > self.original.version
            and self.digests[1] != self.worker.entry_digest
            and self.manifest.path == self.original.path
            and canonical(dict(thaw(self.original.data), version=self.manifest.data["version"]))
            == canonical(thaw(self.manifest.data)),
            "incompatible_replacement",
        )
        self.intent = self.settings()
        self.drained = asyncio.Event()
        self.finished = asyncio.Event()
        self.withdrawn = None
        self.stopping = False
        self.candidate = self.operation = None
        self.validate(self.before, inspect_source=False)

    def settings(self):
        values = self.host.settings[self.cid]
        return canonical(
            [values.get(layer, {}).get(self.pid, {}) for layer in ("plugins", "instance")]
        )

    def authorized(self):
        h, cid, pid = self.host, self.cid, self.pid
        return (
            not self.withdrawn
            and not h._tool_closing
            and h._update_target == pid
            and pid in h._offline_tools
            and h.runtimes.get((cid, pid)) is self.runtime
            and h.manifests.get(pid) is self.original
            and self.runtime.manifest is self.original
            and self.runtime.plugin is self.worker
            and self.worker.host is h
            and self.runtime.companion_id == cid
            and not self.runtime.granted_permissions
            and self.settings() == self.intent
            and h._tool_enabled(cid, pid)
        )

    def validate(self, expected, *, inspect_source=True):
        h, cid, pid = self.host, self.cid, self.pid
        h.operations.require(cid, pid)
        require(self.authorized(), "update_withdrawn")
        if not self.stopping:
            require(
                h.is_active(cid, pid)
                and any(r is self.registration for r in self.runtime.registrations)
                and self.registration.implementation.package is self.worker,
                "stale_generation",
            )
        versions = self.check_state(expected)
        require(not h._config(cid, self.manifest) and not self.runtime.ctx.config, "config_changed")
        h._check_tool_graph(self.manifest)
        if inspect_source:
            source(h, self.manifest, checked=self.digests)
        self.check_candidate()
        return versions

    def versions(self):
        # Reject duplicates at every depth before comparing or rewriting any entry.
        values = json.loads(
            atomic_read(self.host._versions_path(self.cid)), object_pairs_hook=unique_fields
        )
        require(isinstance(values, dict), "invalid_version_record")
        return values

    def check_state(self, expected):
        h, cid, pid = self.host, self.cid, self.pid
        h.operations.require(cid, pid)
        versions = self.versions()
        require(
            not h.journals.path(cid, pid).exists()
            and h.snapshots.state_path(cid, pid).is_dir()
            and h.backup_support(cid, pid)["supported"]
            and canonical(versions.get(pid)) == canonical(expected),
            "inconsistent_state",
        )
        return versions

    def check_reopening(self):
        # A change to the staged entry alone cannot invalidate resident A.
        # Its original registration and the state it owns still have to match.
        h = self.host
        try:
            with h.operations.hold(self.cid, [self.pid], "check_tool"):
                self.check_state(self.before)
                h._check_tool_graph(self.original)
                require(
                    h.runtimes.get((self.cid, self.pid)) is self.runtime
                    and self.runtime.manifest is self.original
                    and self.runtime.plugin is self.worker
                    and self.settings() == self.intent
                    and not h._config(self.cid, self.original)
                    and any(r is self.registration for r in self.runtime.registrations)
                    and self.registration.implementation.package is self.worker,
                    "stale_generation",
                )
        except OperationBusy:
            # No waiting or unlocked recovery reads. Retry on the next
            # availability check, without interrupting an already accepted call.
            h._reopening = self
            return h._accepted(self.registration)
        except Exception as exc:
            h._blocked_worker = self.worker
            h._failure(self.runtime, "update_reopen", exc)
        h._reopening = None
        return h._blocked_worker is not self.worker

    def check_candidate(self):
        h, cid = self.host, self.cid
        if self.candidate:
            b = self.candidate
            require(
                b.ready
                and b.host is h
                and b.entry_digest == self.digests[1]
                and b.runtime.plugin is b
                and b.runtime.manifest is self.manifest
                and b.runtime.companion_id == cid
                and not b.runtime.granted_permissions
                and not b.runtime.ctx.config
                and b.runtime.status == "starting"
                and any(
                    r.point == "tool" and r.implementation.package is b
                    for r in b.runtime.registrations
                ),
                "candidate_unavailable",
            )

    def withdraw(self, reason="update_withdrawn"):
        if self.withdrawn or self.result.outcome == "published":
            return
        self.withdrawn = reason
        self.drained.set()
        if self.operation and self.operation is not asyncio.current_task():
            self.operation.cancel()

    async def drain(self):
        if not self.host._accepted_tools:
            self.drained.set()
            return

        async def expire():
            await self.host.clock.sleep(max(0, self.deadline - self.host.clock.monotonic()))
            self.drained.set()

        timer = asyncio.create_task(expire())
        try:
            await self.drained.wait()
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)

    async def switch(self):
        h, cid, pid = self.host, self.cid, self.pid
        with h.operations.hold(cid, [pid], "tool_update"):
            self.validate(self.before)
            require(h._tool_update is self and not h._accepted_tools, "not_drained")
            if h.clock.monotonic() >= self.deadline:
                raise TimeoutError("drain_timeout")
            self.stopping = True
            self.runtime.status = "quiescing"
            await h._stop(cid, pid, "tool_update")
            old = self.runtime
            require(
                not old.stop_errors
                and old.status == "disabled"
                and not old.calls
                and not old.feeds
                and not old.registrations
                and self.worker.exited_cleanly,
                "stop_failed",
            )
            self.validate(self.before)
            # Reuse only the verified, empty storage. No recovery, directory
            # creation, backend provisioning or public registration at startup.
            runtime = type(old)(cid, self.manifest, old.storage, old.priority)
            runtime.units.append(runtime)
            runtime.ctx = build_context(h, runtime, {}, {})
            b = self.candidate = runtime.plugin = IsolatedPackage(
                runtime, h.clock, h.log, host=h, entry_digest=self.digests[1]
            )
            try:
                with bind_scene():
                    await timed(b.start(runtime.ctx), h.clock, 10, join_cancelled=True)
                    runtime.registrations = tuple(assemble(runtime, tool_factory=b.factory))
                self.validate(self.before)

                # A worker can die during a metadata lock wait even when
                # the injected clock is stationary. Wake only this operation.
                async def watch_exit():
                    await b.withdrawn.wait()
                    self.withdraw("candidate_unavailable")

                watch = asyncio.create_task(watch_exit())
                try:
                    await self.record()
                finally:
                    watch.cancel()
                    await asyncio.gather(watch, return_exceptions=True)
                self.validate(version_entry(self.manifest))
                # No await until all public views refer to the same worker.
                h.manifests[pid] = self.manifest
                h.runtimes[cid, pid] = runtime
                runtime.status = "active"
                h._switch_failure = None
                self.result.outcome = "published"
            except BaseException as exc:
                if not runtime.registrations and not isinstance(exc, asyncio.CancelledError):
                    # The visible failure belongs to this switch. Only B can prove its cleanup.
                    old.status = "start_failed"
                    old.startup_reason = "start_failed"
                    h._switch_failure = (cid, pid, old, b)
                h._failure(runtime, "update_start" if not runtime.registrations else "update", exc)
                runtime.status, runtime.registrations = "disabled", ()
                h._cleanup_worker = b
                await finish_cleanup(self.cleanup())
                raise

    async def cleanup(self):
        b = self.candidate
        try:
            with bind_scene():
                await timed(b.stop(), self.host.clock, 10, join_cancelled=True)
        except (Exception, asyncio.CancelledError) as exc:
            self.host._failure(b.runtime, "update_cleanup", exc)
        finally:
            await b.runtime.processes.close()
            if not b.unsettled:
                self.host._cleanup_worker = None

    async def record(self):
        h, cid, pid = self.host, self.cid, self.pid
        after = version_entry(self.manifest)
        try:
            async with h.operations.metadata(cid):
                versions = self.validate(self.before)
                versions[pid] = after
                self.result.write = "uncertain"
                atomic_write(h._versions_path(cid), canonical(versions), retry_sharing=True)
                self.result.write = "recorded"
        except (Exception, asyncio.CancelledError):
            if self.result.write == "uncertain":
                # Readback only resolves the disk observation. It never
                # recovers the right to publish this attempt.
                try:
                    actual = canonical(self.versions().get(pid))
                    if actual == canonical(self.before):
                        self.result.write = "unchanged"
                    elif actual == canonical(after):
                        self.result.write = "recorded"
                except Exception:
                    pass
            raise

    async def notify(self):
        for event, fields in (
            (
                "plugin.updated",
                {"from": self.before["plugin_version"], "to": self.manifest.data["version"]},
            ),
            ("plugin.enabled", {"companion_id": self.cid}),
        ):
            try:
                await self.host.emit(self.cid, event, {"plugin_id": self.pid, **fields})
            except (Exception, asyncio.CancelledError) as exc:
                self.host._failure(self.candidate.runtime, "update_notification", exc)


class ToolUpdates:
    # Only the offline fixture selects a package, in addition to isolation.
    _update_target = _tool_update = _planned_update = _cleanup_worker = None
    _blocked_worker = _reopening = None
    _tool_closing = False
    last_tool_update = None

    def _check_tool_graph(self, manifest):
        pid = manifest.id
        name = manifest.data["contributes"]["tools"][0]["name"]
        require(
            not any(
                pid in other.data.get("dependencies", {})
                or pid in other.data.get("conflicts", ())
                or any(t["name"] == name for t in other.data["contributes"].get("tools", ()))
                for key, other in self.manifests.items()
                if key != pid
            )
            and not any(pid in v["plugins"] for v in self.credentials.values())
            and not any(plugin == pid for _, plugin in self.unit_configs),
            "conflicting_tool",
        )

    def _initial_digest(self, runtime):
        require(len(self.settings) == 1 and not runtime.granted_permissions, "shared_installation")
        digests = source(self, runtime.manifest)
        self._check_tool_graph(runtime.manifest)
        return digests[1]

    def _tool_enabled(self, cid, pid):
        layers = self.settings.get(cid, {})
        setting = layers.get("plugins", {}).get(pid, {})
        instance = layers.get("instance", {}).get(pid, {})
        return (
            setting.get("enabled") is True
            and not any(
                s.get("approved_permissions") or s.get("config") for s in (setting, instance)
            )
            and len(self.settings) == 1
            and pid not in self._excluded
        )

    def _tool_active(self, runtime):
        return (
            runtime.plugin.ready
            and runtime.plugin is not self._blocked_worker
            and runtime.plugin.host is self
            and runtime.plugin.runtime is runtime
            and self.manifests.get(runtime.manifest.id) is runtime.manifest
            and not runtime.ctx.config
            and not runtime.granted_permissions
            and self._tool_enabled(runtime.companion_id, runtime.manifest.id)
            and (
                not self._reopening
                or self._reopening.worker is not runtime.plugin
                or self._reopening.check_reopening()
            )
        )

    def _pending_update_worker(self):
        return self._cleanup_worker is not None and self._cleanup_worker.unsettled

    def tool_maintenance(self, cid, pid):
        plan = self._tool_update
        return bool(
            plan
            and (cid, pid) == (plan.cid, plan.pid)
            and plan.authorized()
            and plan.result.outcome != "published"
        )

    def accept_tool(self, cid, reg):
        scope = _current.get()
        if (
            not scope
            or scope.finalization.released
            or self._tool_closing
            or (self._tool_update and self._tool_update.result.outcome != "published")
            or reg.plugin_id != self._update_target
            or not self.is_active(cid, reg.plugin_id)
            or (self._reopening and self._reopening.registration is reg)
            or not any(r is reg for r in self.runtimes[cid, reg.plugin_id].registrations)
        ):
            return False
        scope.accepted_tool = reg
        owner = scope.finalization
        if owner not in self._accepted_tools:
            self._accepted_tools[owner] = reg

            def settled():
                self._accepted_tools.pop(owner)
                if self._tool_update and not self._accepted_tools:
                    self._tool_update.drained.set()

            owner.on_complete(settled)
        return True

    def _accepted(self, reg):
        scope = _current.get()
        return (
            reg is not None
            and scope is not None
            and getattr(scope, "accepted_tool", None) is reg
            and self._accepted_tools.get(scope.finalization) is reg
        )

    def _shutdown_updates(self):
        if self._update_target:
            self._tool_closing = True
            if self._tool_update:
                self._tool_update.withdraw()

    def plan_tool_update(self, cid, pid):
        require(
            pid == self._update_target
            and pid in self._offline_tools
            and not self._tool_closing
            and not self._tool_update
            and self.is_active(cid, pid)
            and not self._pending_update_worker(),
            "update_unavailable",
        )
        with self.operations.hold(cid, [pid], "inspect_tool"):
            self._planned_update = ToolUpdate(self, cid, pid)
            return self._planned_update

    async def update_tool(self, cid, pid):
        try:
            plan = self.plan_tool_update(cid, pid)
        except Exception as exc:
            self.last_tool_update = UpdateResult(self, cid, pid, error=exc)
            return self.last_tool_update
        return await self.apply_tool_update(plan)

    async def apply_tool_update(self, plan):
        if self._planned_update is not plan or self._tool_update:
            return UpdateResult(self, plan.cid, plan.pid, error=ValueError("stale_plan"))
        self._planned_update = None
        result = plan.result
        try:
            with self.operations.hold(plan.cid, [plan.pid], "tool_update"):
                plan.validate(plan.before)
                self._tool_update = plan
                plan.deadline = self.clock.monotonic() + 30
            await plan.drain()
            if self.clock.monotonic() >= plan.deadline:
                raise TimeoutError("drain_timeout")
            require(not plan.withdrawn, plan.withdrawn)
            plan.operation = asyncio.create_task(plan.switch())
            try:
                await plan.operation
            except asyncio.CancelledError:
                if not plan.withdrawn:
                    raise
                raise ValueError(plan.withdrawn) from None
            finally:
                plan.operation = None
        except (Exception, asyncio.CancelledError) as exc:
            if result.outcome != "published":
                result.error = exc
                if isinstance(exc, MetadataLockTimeout) or (
                    isinstance(exc, TimeoutError) and not plan.stopping
                ):
                    result.outcome = "timed_out"
                elif plan.stopping:
                    result.outcome = "failed"
                elif self._tool_update is plan:
                    result.outcome = "abandoned"
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            if (
                self._tool_update is plan
                and not plan.stopping
                and not self._tool_closing
                and self.is_active(plan.cid, plan.pid)
            ):
                plan.check_reopening()
            self._tool_update = None
            self.last_tool_update = result
            plan.finished.set()
            # Cancellation may arrive between publication in the owner task
            # and resumption of its waiter. Notifications still belong to B.
            if result.outcome == "published":
                _, cancelled = await finish_cleanup(plan.notify())
                if cancelled:
                    raise asyncio.CancelledError
        return result
