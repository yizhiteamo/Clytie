"""Bounded web reference maintenance on the ledger owner, with separate file verification."""

import asyncio
import json
from contextlib import nullcontext

from clytie.backup.asset_references import ledger_references
from clytie.backup.coordination import run_sync
from clytie.kernel.ledger import INTENT_TERMINAL, clear_web_part
from clytie.plugin_host.locking import OperationBusy, file_lock
from clytie.plugin_host.snapshots import atomic_read, atomic_write, canonical

from .policy import Suspended, activate, instant
from .store import AssetError, validate_registry
from .upgrade import MARKER, POLICY, prepare

_TABLES = ("invocation", "intent", "inbound", "inbound_media", "audit")


def _expired(row, policy, now):
    if not row or row.get("status") != "ok":
        return False
    try:
        finished = instant(row.get("finished_at"))
        acquired = instant(row.get("web_images_acquired_at", finished))
    except (ValueError, TypeError, OverflowError):
        return False
    return not policy.allows(acquired, finished, now)


def _unlink_references(ledger, table, value, policy, now):
    if table == "invocation":
        material = (value.get("result") or {}).get("material")
        if material and material.get("images") and _expired(value, policy, now):
            material["images"] = []
            value["material_first_frames"] = []
            value.pop("web_images_shareable", None)
            return True
    elif table == "intent" and value["status"] in INTENT_TERMINAL:
        changed = False
        for index, link in enumerate(value.get("web_image_sources") or ()):
            if link and _expired(ledger.get("invocation", link["invocation_id"]), policy, now):
                clear_web_part(value, index)
                changed = True
        if changed:
            ledger.invalidate_visibility(value.get("conversation_id"))
        return changed
    return False


def _removal(store, aid):
    return store._safe(f"shared/assets/web-removals/{aid}.json")


def recover_removals(store):
    # Only a previously verified exclusive registration authorizes completing
    # the registry half of an interrupted deletion. A new file is never unlinked here.
    for path in store._safe("shared/assets/web-removals").glob("*.json"):
        with store._lock("registry").commit():
            saved = validate_registry(json.loads(atomic_read(store._safe(path))))
            (row,) = saved.registrations
            if row.web != "exclusive" or path != _removal(store, row.asset_id):
                raise AssetError("web_removal_invalid")
            current = store.snapshot()
            target = store._safe(row.path)
            if target.exists():
                resolved = store.resolve(current, row.companion_id, row.asset_id)
                store.verify_resolved(resolved)
                target.chmod(0o444)
            elif row in current.registrations and saved.revision == current.revision:
                store._save([r for r in current.registrations if r != row])
            elif any(r.path == row.path for r in current.registrations):
                raise AssetError("web_removal_changed")
            path.unlink()


def initialize(store, cid, config):
    marker = store._safe(MARKER)

    def apply():
        try:
            return activate(store, config)
        except (OSError, ValueError):
            if not marker.exists() or json.loads(atomic_read(marker)) != {"phase": "ready"}:
                raise
            store.web_policy = Suspended()

    if (
        marker.exists()
        and json.loads(atomic_read(marker)) == {"phase": "ready"}
        and store.registry_path.exists()
        and not store._safe(POLICY).exists()
    ):
        store.web_policy = Suspended()
    else:
        prepare(store, cid, apply)
    store.max_web_bytes = config.get("web_image_cache", {}).get("max_bytes", 2_000_000_000)
    recover_removals(store)
    store.recover_web()
    return not isinstance(store.web_policy, Suspended)


class WebMaintenance:
    """A scan can span ticks. Any intervening ledger use vetoes release this cycle."""

    def __init__(self, store, ledger, cid, dependencies=frozenset, log=None):
        self.store, self.ledger, self.cid = store, ledger, cid
        self.dependencies, self.log = dependencies, log
        self.lock = asyncio.Lock()
        self.last_counts = None
        self.candidates = None

    def _observe(self, table, value):
        if self.candidates:
            try:
                self.candidates.difference_update(ledger_references(table, value))
            except ValueError:
                self.candidates.clear()

    def _scan(self):
        if self.candidates is None:
            from .capacity import usage

            snapshot = self.store.snapshot()
            if self.log:
                counts = {
                    kind: sum(r.web == kind for r in snapshot.registrations)
                    for kind in ("pending", "shared", "exclusive")
                }
                counts["bytes"] = usage(self.store, snapshot)
                if counts != self.last_counts:
                    self.log.info("web_cache_inventory", **counts)
                    self.last_counts = counts
            self.candidates = {
                r.asset_id
                for r in snapshot.registrations
                if r.companion_id == self.cid and r.web == "exclusive"
            }
            self.ledger.watch_web_references(self._observe)
            self.table, self.after = 0, 0
        remaining = 64
        ledger = self.ledger
        now = self.store.clock.now()
        while self.table < len(_TABLES) and remaining:
            table = _TABLES[self.table]
            with ledger.transaction() if table in ("invocation", "intent") else nullcontext():
                rows = ledger.db.execute(
                    f'SELECT rowid,id,data FROM "{table}" WHERE rowid>? ORDER BY rowid LIMIT ?',
                    (self.after, remaining),
                ).fetchall()
                for _, key, raw in rows:
                    value = json.loads(raw)
                    if _unlink_references(ledger, table, value, self.store.web_policy, now):
                        ledger.put(table, key, value)
                    self._observe(table, value)
            if len(rows) == remaining:
                self.after = rows[-1][0]
            else:
                self.table += 1
                self.after = 0
            remaining -= len(rows)
        if self.table == len(_TABLES):
            if self.candidates:
                return next(iter(self.candidates))
            self._reset()
        return None

    def _reset(self):
        self.ledger.watch_web_references(None)
        self.candidates = None

    def _verify(self, aid):
        store = self.store
        if aid in self.dependencies():
            return None
        resolved = store.resolve(store.snapshot(), self.cid, aid)
        if resolved.registration.web != "exclusive":
            return None
        store.verify_resolved(resolved)
        return resolved

    def _release(self, aid, resolved):
        if aid not in self.candidates or not resolved:
            return
        store = self.store
        owner = {"operation": "web_reclaim"}
        with (
            file_lock(store._safe("shared/assets/web-capture.lock"), owner),
            file_lock(store._lock(f"web-{aid}").path, owner),
            file_lock(store._lock(f"object-{aid}").path, owner),
            store._lock("registry").commit(),
            store.pin_lock,
        ):
            if store.pins[aid] or store._safe(f"shared/assets/web-operations/{aid}.json").exists():
                return
            row = resolved.registration
            current = store.snapshot()
            if [r for r in current.registrations if r.path == row.path] != [row]:
                return
            store.check_identity(resolved)
            journal = _removal(store, aid)
            atomic_write(
                journal,
                canonical(dict(format=2, revision=current.revision, registrations=[row.as_dict()])),
            )
            try:
                resolved.path.chmod(0o600)
                resolved.path.unlink()
            except OSError:
                if resolved.path.exists():
                    resolved.path.chmod(0o444)
                raise
            store._save([r for r in current.registrations if r != row])
            journal.unlink()

    def _finish(self, aid, resolved):
        try:
            self._release(aid, resolved)
        except OperationBusy:
            pass
        finally:
            self.candidates.discard(aid)
            if not self.candidates:
                self._reset()

    async def step(self):
        if self.lock.locked():
            return
        async with self.lock:
            aid = await run_sync(self.ledger, self._scan)
            if aid:
                try:
                    resolved = await asyncio.to_thread(self._verify, aid)
                except (KeyError, OSError, ValueError):
                    await run_sync(self.ledger, self._finish, aid, None)
                    raise
                await run_sync(self.ledger, self._finish, aid, resolved)

    async def maintain(self):
        while True:
            await self.store.clock.sleep(60)
            try:
                await self.step()
            except Exception:
                self.log.warning("web_cache_maintenance_deferred")
