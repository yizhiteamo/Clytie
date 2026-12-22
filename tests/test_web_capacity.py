import asyncio

import pytest

from clytie.assets import AssetStore
from clytie.sdk.testing import MockClock


@pytest.fixture
def store(tmp_path):
    value = AssetStore(tmp_path, MockClock())
    value.max_web_bytes = 4
    return value


async def put(store, data):
    return await store.put_web("companion_a", data, "image/png", "fixture")


async def test_competing_writes_reserve_only_new_bytes(store):
    from clytie.sdk import AssetQuotaExceeded

    results = await asyncio.gather(put(store, b"abcd"), put(store, b"efgh"), return_exceptions=True)
    assert sum(isinstance(r, AssetQuotaExceeded) for r in results) == 1
    index = next(i for i, r in enumerate(results) if not isinstance(r, BaseException))
    ref = results[index]
    assert store.web_bytes() == 4
    assert await put(store, (b"abcd", b"efgh")[index]) == ref
    with pytest.raises(AssetQuotaExceeded):
        await put(store, b"x")
    with pytest.raises(KeyError):
        await store.bind("companion_a").read(ref.asset_id)
    store.max_web_bytes = 1
    assert await put(store, (b"abcd", b"efgh")[index]) == ref
    assert store.web_bytes() == 4


async def test_interrupted_publication_is_charged_until_release(store, monkeypatch):
    from clytie.sdk import AssetQuotaExceeded

    def fail(*args, **kwargs):
        raise OSError("fixture")

    with monkeypatch.context() as m:
        m.setattr(store, "_save", fail)
        with pytest.raises(OSError):
            await put(store, b"abcd")
    recovered = AssetStore(store.home, store.clock)
    recovered.max_web_bytes = 4
    recovered.recover_web()
    assert recovered.web_bytes() == 4
    with pytest.raises(AssetQuotaExceeded):
        await put(recovered, b"x")
    ref = await put(recovered, b"abcd")
    assert (
        recovered.resolve(recovered.snapshot(), "companion_a", ref.asset_id).path.read_bytes()
        == b"abcd"
    )
    assert recovered.web_bytes() == 4


async def test_failed_write_without_residue_releases_reservation(store, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("fixture")

    with monkeypatch.context() as m:
        m.setattr(store, "_publish", fail)
        with pytest.raises(OSError):
            await put(store, b"abcd")
    assert store.web_bytes() == 0
    assert await put(store, b"efgh")
