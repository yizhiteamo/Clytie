"""Web references, physical release and receipt continuity in temporary instances."""

import pytest

from clytie.assets import AssetStore
from clytie.assets.policy import activate
from clytie.assets.upgrade import prepare
from clytie.backup.source import capture_instance
from clytie.kernel.ledger import Ledger
from clytie.sdk.types import ImagePart, Receipt, ToolCall

from .test_backup_assets_integration import restore
from .test_backup_source import fictional
from .test_kernel_ledger import intent
from .test_kernel_reactions import fixture
from .test_ledger_material_images import web_result
from .test_vision_image import encoded_image

CID = "companion_a"
DAY = 24 * 3600


async def test_independent_sources_keep_positions_receipt_and_package(short_tmp_path):
    from clytie.assets.maintenance import WebMaintenance

    root = short_tmp_path
    home, _ = fictional(root)
    base = home / "companions" / CID
    ledger, _, _, clock, trace = fixture(base)
    store = AssetStore(home, clock)
    activate(store, {})
    sources, refs = [], []
    try:
        for i, color in enumerate(("blue", "green")):
            if i:
                clock.advance(2 * DAY)
                row, _ = ledger.claim_invocation(
                    trace,
                    "echo-tool",
                    ToolCall(call_id="next", tool="echo", arguments={}),
                    "second",
                    timeout=600,
                    schema={},
                )
                assert row["invocation_id"] != sources[0]["invocation_id"]
            else:
                (row,) = ledger.rows("invocation")
            ref = await store.put_web(
                CID, encoded_image("PNG", color=color), "image/png", "fixture"
            )
            key = row["invocation_id"]
            from clytie.plugin_host.material_images import HostedToolResult

            result = HostedToolResult(
                **web_result([ref]).model_dump(),
                web_images_acquired_at=clock.now(),
                first_frames=(False,),
            )
            assert ledger.finish_invocation(key, result, web_images_shareable=True)
            sources.append(dict(invocation_id=key, source_offset=0))
            refs.append(ref)
        clock.advance(DAY)
        msg = intent(ledger, trace).model_copy(update={"parts": [ImagePart(asset=r) for r in refs]})
        key = msg.intent_id
        assert ledger.seal(trace, "ok", [msg], web_sources={key: sources})
        n = ledger.begin_attempt(key)
        ledger.record_receipt(
            key,
            n,
            Receipt(intent_id=key, status="sent", at=clock.now(), platform_message_id="fixture"),
        )
        attempts = ledger.rows("attempt")
        clock.advance(4 * DAY)
        assert [store.web_policy.active(r, clock.now()) for r in ledger.rows("invocation")] == [
            False,
            True,
        ]
    finally:
        ledger.close()

    async def roundtrip(label, expected):
        stage = root / label
        capture = await capture_instance(
            home, clock, stage, source_instance_id="fixture", epoch=label
        )
        assert capture["manifest"]["completeness"] == "complete", capture["missing"]
        assert {a["asset_id"] for a in capture["manifest"]["assets"]} == {
            r.asset_id for r in expected
        }
        folder = root / (label + "-check")
        folder.mkdir()
        target, _ = restore(capture, stage, folder, clock)
        restored = Ledger(target / "companions" / CID / "ledger/ledger.sqlite3", CID, clock)
        try:
            assert restored.rows("attempt") == attempts
            assert restored.get("intent", key)["status"] == "sent"
            with pytest.raises(ValueError):
                restored.begin_attempt(key)
            assert restored.get("intent", key)["web_image_sources"] == (
                sources if len(expected) == 2 else [None, sources[1]]
            )
        finally:
            restored.close()

    await roundtrip("before", refs)
    ledger = Ledger(base / "ledger/ledger.sqlite3", CID, clock)
    try:
        maintenance = WebMaintenance(store, ledger, CID)
        await maintenance.step()
        first = ledger.get("invocation", sources[0]["invocation_id"])
        assert first["result"]["material"]["text"] and first["result"]["material"]["images"] == []
        assert first["material_first_frames"] == [] and not first.get("web_images_shareable")
        row = ledger.get("intent", key)
        assert row["web_image_sources"] == [None, sources[1]]
        assert row["parts"][0]["asset"] is row["parts"][0]["raw_ref"] is None
        assert row["parts"][1]["asset"]["asset_id"] == refs[1].asset_id
        assert ledger.rows("attempt") == attempts
        assert store.web_bytes() == refs[1].size
        assert not (store.root / "objects" / refs[0].asset_id).exists()
    finally:
        ledger.close()
    await roundtrip("after", refs[1:])


async def test_holds_recheck_and_interrupted_release(tmp_path, monkeypatch):
    from clytie.assets.maintenance import WebMaintenance, recover_removals
    from clytie.assets.store import web_writes
    from clytie.plugin_host.locking import file_lock

    ledger, _, _, clock, _ = fixture(tmp_path)
    store = AssetStore(tmp_path, clock)
    prepare(store, CID, lambda: activate(store, {}))
    job = WebMaintenance(store, ledger, CID)
    try:
        with web_writes():
            ref = await store.put_web(CID, b"unused", "image/png", "fixture")
            await job.step()
            assert store.web_bytes() == 6
        with file_lock(store.root / "web-capture.lock", {"operation": "test"}):
            await job.step()
            assert store.web_bytes() == 6
        with store.hold(ref.asset_id):
            await job.step()
            assert store.web_bytes() == 6
        resolved = store.resolve(store.snapshot(), CID, ref.asset_id)
        with monkeypatch.context() as patch:

            def fail(*args, **kwargs):
                raise OSError("interrupted")

            patch.setattr(store, "_save", fail)
            with pytest.raises(OSError):
                await job.step()
        assert not resolved.path.exists() and store.web_bytes() == 6
        recover_removals(store)
        assert store.web_bytes() == 0
        ref = await store.put_web(CID, b"again", "image/png", "fixture")
        with ledger.transaction():
            ledger.audit("service.call", asset_ids=[ref.asset_id])
        await job.step()
        assert store.web_bytes() == 5
        store.max_web_bytes = 10
        store.reclaim_web = job.step
        orphan = await store.put_web(CID, b"extra", "image/png", "fixture")
        replacement = await store.put_web(CID, b"other", "image/png", "fixture")
        assert not (store.root / "objects" / orphan.asset_id).exists()
        assert (store.root / "objects" / replacement.asset_id).exists()
        assert store.web_bytes() == 10
    finally:
        ledger.close()


async def test_same_content_last_source_and_new_use_between_batches(tmp_path):
    from clytie.assets.maintenance import WebMaintenance

    ledger, _, _, clock, trace = fixture(tmp_path)
    store = AssetStore(tmp_path, clock)
    activate(store, {})
    job = WebMaintenance(store, ledger, CID)
    try:
        ref = await store.put_web(CID, b"same", "image/png", "fixture")
        (first,) = ledger.rows("invocation")
        assert ledger.finish_invocation(first["invocation_id"], web_result([ref]))
        clock.advance(2 * DAY)
        next_row, _ = ledger.claim_invocation(
            trace,
            "echo-tool",
            ToolCall(call_id="b", tool="echo", arguments={}),
            "other",
            timeout=60,
            schema={},
        )
        assert ledger.finish_invocation(next_row["invocation_id"], web_result([ref]))
        clock.advance(5 * DAY)
        await job.step()
        assert [len(r["result"]["material"]["images"]) for r in ledger.rows("invocation")] == [0, 1]
        assert store.web_bytes() == 4
        clock.advance(2 * DAY)
        with ledger.transaction():
            for _ in range(65):
                ledger.audit("fixture")
        await job.step()
        assert store.web_bytes() == 4
        product = await store.put(CID, b"same", "image/png", "drawing")
        await job.step()
        assert store.web_bytes() == 0
        assert await store.bind(CID).read(product.asset_id) == b"same"
    finally:
        ledger.close()
