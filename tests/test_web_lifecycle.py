"""针对资产归属、过期和文件身份的离线边界。"""

import json
import sqlite3

import pytest

from clytie.assets import AssetError, AssetStore, validate_registry
from clytie.sdk.testing import MockClock

CID = "companion_a"


@pytest.fixture
def store(tmp_path):
    return AssetStore(tmp_path, MockClock())


async def test_registry_upgrade_and_recovery(store):
    from clytie.assets import upgrade

    refs = [await store.put(CID, bytes([i]), "image/png", "fixture") for i in range(3)]
    original = store.snapshot().as_dict()
    original["format"] = 1
    store.registry_path.write_text(json.dumps(original), encoding="utf8")
    db = store.home / "companions" / CID / "ledger" / "ledger.sqlite3"
    db.parent.mkdir(parents=True)

    with sqlite3.connect(db) as conn:
        conn.execute("create table invocation(id text, data text)")
        conn.execute(
            "insert into invocation values (?, ?)",
            (
                "sample",
                json.dumps(
                    dict(
                        status="ok",
                        result=dict(
                            material=dict(images=[r.model_dump() for r in refs[:2]]),
                            assets=[refs[1].model_dump()],
                        ),
                    )
                ),
            ),
        )
    conn.close()
    before = db.read_bytes()
    pending = store.root / "pending" / "fixture.pending"
    pending.write_bytes(b"incomplete")

    def interrupt():
        assert store.snapshot().format == 2
        raise OSError("interrupted")

    with pytest.raises(OSError):
        upgrade.prepare(store, CID, interrupt)
    assert store.snapshot().as_dict() == original
    assert db.read_bytes() == before and pending.read_bytes() == b"incomplete"
    policy = store._safe(upgrade.POLICY)
    upgrade.prepare(store, CID, lambda: policy.write_bytes(b"{}"))
    first, second, third = store.snapshot().registrations
    assert first.web == "pending" and second.web == "shared" and third.web is None
    with pytest.raises(KeyError):
        await store.bind(CID).read(first.asset_id)
    assert await store.bind(CID).read(second.asset_id) == bytes([1])
    assert await store.bind(CID).read(third.asset_id) == bytes([2])
    assert store.resolve(store.snapshot(), CID, first.asset_id).path.exists()
    for version in (1, 3, True):
        with pytest.raises(AssetError):
            validate_registry({**store.snapshot().as_dict(), "format": version})


async def test_interrupted_upgrade_preserves_changed_files(store, monkeypatch):
    from clytie.assets import upgrade

    ref = await store.put(CID, b"original", "image/png", "fixture")
    previous = store.registry_path.read_bytes()
    pending = store.root / "pending" / "interrupted.pending"
    pending.write_bytes(b"original")
    with monkeypatch.context() as patch:

        def crash(*args):
            raise RuntimeError("simulated loss of process")

        patch.setattr(upgrade, "_rollback", crash)
        with pytest.raises(RuntimeError):
            upgrade.prepare(store, CID, lambda: crash())
    pending.write_bytes(b"later")
    with pytest.raises(AssetError, match="state_changed"):
        upgrade.prepare(store, CID, lambda: None)
    assert pending.read_bytes() == b"later"
    pending.write_bytes(b"original")
    with pytest.raises(AssetError, match="rolled_back"):
        upgrade.prepare(store, CID, lambda: None)
    assert previous == store.registry_path.read_bytes()
    assert await store.bind(CID).read(ref.asset_id) == b"original"
