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
    inbound = await store.put(CID, b"media", "image/png", "platform", inbound_only=True)
    original = store.snapshot().as_dict()
    original["format"] = 1
    store.registry_path.write_text(json.dumps(original), encoding="utf8")
    db = store.home / "companions" / CID / "ledger" / "ledger.sqlite3"
    db.parent.mkdir(parents=True)

    with sqlite3.connect(db) as conn:
        conn.execute("create table invocation(id text, data text)")
        conn.execute("create table inbound_media(id text, data text)")
        conn.execute(
            "insert into inbound_media values (?,?)",
            (
                "media",
                json.dumps(
                    dict(status="ok", asset_id=inbound.asset_id, asset=inbound.model_dump())
                ),
            ),
        )
        conn.execute(
            "insert into invocation values (?, ?)",
            (
                "sample",
                json.dumps(
                    dict(
                        status="ok",
                        result=dict(
                            material=dict(images=[r.model_dump() for r in [*refs[:2], inbound]]),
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
    first, second, third, known = store.snapshot().registrations
    assert known.inbound_only and known.web == "shared"
    from clytie.assets.store import model_image_access

    with model_image_access(CID, "model", [inbound]):
        assert await store.bind(CID, "model").read(inbound.asset_id) == b"media"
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


def test_policy_switch_does_not_visit_inventory(store, monkeypatch):
    from clytie.assets.policy import activate

    day = 24 * 3600
    clock = store.clock
    start = clock.now()

    def forbidden(*args):
        pytest.fail("inventory read on policy path")

    monkeypatch.setattr(store, "snapshot", forbidden)
    monkeypatch.setattr(store, "_lock", forbidden)

    def switch(days, article=None):
        return activate(
            store,
            {
                "web_image_cache": {"retention_days": days},
                "ledger": {"content_retention_days": article},
            },
        )

    policy = switch(7)
    clock.advance(2 * day)
    second = clock.now()
    clock.advance(3 * day)
    third = clock.now()
    clock.advance(2 * day)
    assert not policy.allows(start, start, clock.now())
    policy = switch(30)
    assert not policy.allows(start, start, clock.now())
    assert policy.allows(second, second, clock.now())
    policy = switch(3)
    assert not policy.allows(second, second, clock.now())
    assert policy.allows(third, third, clock.now())
    policy = switch(30)
    assert not policy.allows(second, second, clock.now())
    assert policy.allows(third, third, clock.now())
    switch(30, 1)
    fourth = clock.now()
    clock.advance(1)
    finished = clock.now()
    clock.advance(day - 1)
    policy = switch(30)
    assert policy.allows(fourth, finished, clock.now())
    assert not policy.allows(fourth, fourth, clock.now())
    switch(3)
    clock.advance(day * 4)
    assert not switch(30).allows(fourth, finished, clock.now())


def test_corrupt_policy_is_not_reinitialized(store):
    from clytie.assets.policy import activate

    activate(store, {})
    path = store.root / "web-image-policy.json"
    path.write_bytes(b"{}")
    with pytest.raises(AssetError):
        activate(store, {})
    assert path.read_bytes() == b"{}"
