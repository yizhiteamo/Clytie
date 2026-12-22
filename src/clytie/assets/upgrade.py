"""One-time, offline-compatible upgrade of image registrations.

Only the registry and policy are replaced. The ledger and object files are
immutable inputs throughout the upgrade. A rollback must verify those inputs
before restoring either metadata file.
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from clytie.backup.coordination import companion_coordinator
from clytie.plugin_host.snapshots import (
    UpgradeSnapshots,
    atomic_write,
    canonical,
    contained,
    identifier,
)
from clytie.plugin_host.support import HostLog
from clytie.sdk.types import AssetRef

from .store import AssetError, _regular

REGISTRY = "shared/assets/registry.json"
POLICY = "shared/assets/web-image-policy.json"
MARKER = "shared/assets/web-image-upgrade.json"


def classify(snapshot, db, cid, *, frozen=False):
    """Old ownership is ambiguous unless an independent use is attested."""
    web, products, inbound = set(), set(), set()
    if db.exists():
        # Only standalone SQLite backup copies have no live WAL to consult.
        flags = "?mode=ro&immutable=1" if frozen else "?mode=ro"
        with closing(sqlite3.connect(db.as_uri() + flags, uri=True)) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invocation'"
            ).fetchone():
                for (raw,) in conn.execute("SELECT data FROM invocation"):
                    inv = json.loads(raw)
                    if inv.get("status") != "ok" or inv.get("companion_id", cid) != cid:
                        continue
                    result = inv.get("result") or {}
                    material = result.get("material") or {}
                    web.update(
                        AssetRef.model_validate(r).asset_id for r in material.get("images", ())
                    )
                    products.update(
                        AssetRef.model_validate(r).asset_id for r in result.get("assets", ())
                    )
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_media'"
            ).fetchone():
                from clytie.backup.asset_references import ledger_references

                for (raw,) in conn.execute("SELECT data FROM inbound_media"):
                    inbound.update(ledger_references("inbound_media", json.loads(raw)))
    for row in snapshot.registrations:
        if row.companion_id != cid or row.asset_id not in web:
            yield row
        elif (
            row.asset_id in products
            or row.appearance_only
            or row.shared_with
            or (row.inbound_only and row.asset_id in inbound)
        ):
            yield replace(row, web="shared")
        else:
            # Old converted images could also be inbound media. Neither the
            # flag nor an absent product proves that deletion is safe.
            yield replace(row, web="pending", inbound_only=False)


def _files(store, cid):
    for directory in (
        f"companions/{cid}/ledger",
        "shared/assets/objects",
        "shared/assets/pending",
        "shared/assets/web-operations",
    ):
        for path in store._safe(directory).rglob("*"):
            contained(store.home, path)
            if not path.is_dir() and path.name not in (".lock", "ledger.sqlite3-shm"):
                yield path
    for name in (REGISTRY, POLICY, f"companions/{cid}/appearance.yaml"):
        path = store._safe(name)
        if path.exists():
            yield path
    for row in store.snapshot().registrations:
        if not row.path.startswith("shared/assets/objects/"):
            yield store._safe(row.path)


def _digest(path):
    _regular(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _key(store, create=False):
    return UpgradeSnapshots(store.home, store.clock, HostLog())._key(create=create)


def _backup(store, cid):
    from clytie.backup.container import pack, unpack

    directory = store._safe("backups/web-images")
    directory.mkdir(parents=True, exist_ok=True)
    name = uuid4().hex
    path = directory / (name + ".enc")
    key = _key(store, True)
    with TemporaryDirectory(dir=directory) as stage, TemporaryDirectory(dir=directory) as verify:
        expected = {}
        for source in _files(store, cid):
            relative = source.relative_to(store.home).as_posix()
            expected[relative] = _digest(source)
            target = Path(stage) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, target)
        pack(Path(stage), path, key, dict(kind="web_images", cid=cid))
        envelope = unpack(path, Path(verify), key)
        if {r["path"]: r["sha256"] for r in envelope["files"]} != expected:
            raise AssetError("web_snapshot_invalid")
    return name


def _rollback(store, cid, name):
    from clytie.backup.container import unpack

    if len(name) != 32 or UUID(name).hex != name:
        raise AssetError("web_snapshot_invalid")
    path = store._safe(f"backups/web-images/{name}.enc")
    with TemporaryDirectory(dir=path.parent) as target:
        result = unpack(path, Path(target), _key(store))
        if result["manifest"] != dict(kind="web_images", cid=cid):
            raise AssetError("web_snapshot_invalid")
        expected = {
            r["path"]: r["sha256"] for r in result["files"] if r["path"] not in (REGISTRY, POLICY)
        }
        current = {
            p.relative_to(store.home).as_posix(): _digest(p)
            for p in _files(store, cid)
            if p not in (store.registry_path, store._safe(POLICY))
        }
        if current != expected:
            raise AssetError("web_upgrade_state_changed")
        for rel in (REGISTRY, POLICY):
            backup = Path(target) / rel
            if backup.is_file():
                atomic_write(store._safe(rel), backup.read_bytes())
            elif store._safe(rel).exists():
                store._safe(rel).unlink()
        store._safe(MARKER).unlink()


def prepare(store, cid, activate):
    """Caller owns the offline ledger gate, before any plugin is admitted."""
    cid = identifier(cid)
    marker = store._safe(MARKER)
    if marker.exists() and json.loads(marker.read_bytes()) == {"phase": "ready"}:
        if not store.registry_path.exists() or not store._safe(POLICY).exists():
            raise AssetError("web_metadata_missing")
        return activate()
    with (
        companion_coordinator(store.home, cid, store.clock).commit(),
        store._lock("registry").commit(),
    ):
        if marker.exists():
            state = json.loads(marker.read_bytes())
            if state.get("phase") == "migrating":
                _rollback(store, cid, state["snapshot"])
                raise AssetError("web_upgrade_rolled_back")
            if state != {"phase": "ready"}:
                raise AssetError("web_upgrade_invalid")
            return activate()
        snapshot = store.snapshot()
        if snapshot.format == 2:
            if not store._safe(POLICY).exists():
                raise AssetError("web_policy_missing")
            result = activate()
            atomic_write(marker, canonical(dict(phase="ready")))
            return result
        name = (
            _backup(store, cid)
            if store.registry_path.exists()
            or store.root.joinpath("objects").exists()
            or store.root.joinpath("pending").exists()
            else None
        )
        if name:
            atomic_write(marker, canonical(dict(phase="migrating", snapshot=name)))
        try:
            rows = tuple(
                classify(snapshot, store._safe(f"companions/{cid}/ledger/ledger.sqlite3"), cid)
            )
            store._save(rows, version=2)
            result = activate()
            if store.snapshot().registrations != rows:
                raise AssetError("web_upgrade_invalid")
            atomic_write(marker, canonical(dict(phase="ready")))
            return result
        except BaseException:
            if name:
                _rollback(store, cid, name)
            else:
                # Fresh installations have no previous asset state.
                if store.registry_path.exists():
                    store.registry_path.unlink()
            raise
