from types import SimpleNamespace

import pytest

from clytie.assets import AssetStore
from clytie.backup.asset_references import ledger_references
from clytie.backup.runtime_capture import capture_online
from clytie.backup.source import capture_instance
from clytie.config import load_home
from clytie.kernel.ledger import SCHEMA_VERSION, Ledger
from clytie.kernel.migration import LedgerRuntime
from clytie.kernel.service import Kernel
from clytie.plugin_host import PluginHost
from clytie.plugin_host.material_images import HostedToolResult
from clytie.sdk.types import AssetRef, ToolCall, ToolResult

from .test_backup_assets_integration import restore
from .test_backup_source import ROOT, fictional
from .test_kernel_reactions import fixture
from .test_kernel_service import Capability, new_record
from .test_vision_image import encoded_image


def web_result(images):
    return ToolResult(
        call_id="call",
        status="ok",
        content="Fictional page",
        data={"first_frames": "plugin-defined"},
        material=dict(
            title="Example", text="Fictional page", url="https://example.test/", images=images
        ),
    )


def test_text_tool_metadata_is_separate_from_host_image_observations(tmp_path):
    class TextResult(ToolResult):
        source_image_bytes: int = 0
        rejected_images: int = 2

    ledger, *_ = fixture(tmp_path)
    try:
        (inv,) = ledger.rows("invocation")
        result = TextResult(call_id="call", status="ok", content="Fictional text", data={})
        assert ledger.finish_invocation(inv["invocation_id"], result)
        assert not any(row["kind"] == "tool.material_images" for row in ledger.rows("audit"))
    finally:
        ledger.close()


@pytest.mark.parametrize("accepted", [False, True])
def test_late_page_images_keep_only_counts_and_separate_products(tmp_path, accepted):
    ledger, *_ = fixture(tmp_path)
    try:
        (inv,) = ledger.rows("invocation")
        cancelled = ToolResult(call_id="call", status="cancelled", content="", data={})
        assert ledger.finish_invocation(inv["invocation_id"], cancelled)
        image = AssetRef(asset_id="a" * 64, media_type="image/png", size=42, origin="fictional")
        product = image.model_copy(update={"asset_id": "b" * 64})
        page = web_result([image] if accepted else []).model_copy(update={"assets": [product]})
        late = HostedToolResult(
            **page.model_dump(),
            first_frames=(False,) if accepted else (),
            rejected_images=int(not accepted),
            source_image_bytes=image.size,
        )
        assert not ledger.finish_invocation(inv["invocation_id"], late)
        assert ledger.rows("invocation")[0]["result"] == cancelled.model_dump(mode="json")
        audits = ledger.rows("audit")
        (summary,) = [row for row in audits if row["kind"] == "tool.material_images"]
        assert (summary["accepted"], summary["rejected"], summary["source_bytes"]) == (
            int(accepted),
            int(not accepted),
            image.size,
        )
        (record,) = [row for row in audits if row["kind"] == "late_result"]
        assert record["content"] == {"status": "ok", "assets": [product.model_dump()]}
        assert ledger_references("audit", record) == {product.asset_id}
    finally:
        ledger.close()


@pytest.mark.parametrize("expired", [False, True])
async def test_material_image_sources_retention_and_encrypted_restore(short_tmp_path, expired):
    tmp_path = short_tmp_path
    home, clock = fictional(tmp_path)
    cid = "companion_a"
    runtime = LedgerRuntime(home, cid, clock)
    ledger = await runtime.open()
    host = PluginHost(ROOT, home, clock=clock)
    report = load_home(home, repo_root=ROOT)
    host.configure_report(report)
    host.memory_store(cid, {}, {})
    owner = SimpleNamespace(
        home=home,
        cid=cid,
        clock=clock,
        host=host,
        runtime=runtime,
        report=report,
        management_requests=set(),
    )
    kernel = Kernel(ledger, clock, {}, permissions=lambda *_: True, quota=lambda *_: True)
    store = host.asset_store
    first_bytes = encoded_image("PNG", color="blue")
    second_bytes = encoded_image("PNG", color="green")
    previous = await store.put(cid, first_bytes, "application/octet-stream", "other-tool")
    # The host identified a format which differs from the original product's declared type.
    first = previous.model_copy(update={"media_type": "image/png"})
    second = await store.put(cid, second_bytes, "image/png", "material_image", inbound_only=True)
    images = [first, second]
    stored_result = HostedToolResult(
        **web_result(images).model_dump(),
        first_frames=(False, True),
        rejected_images=1,
        source_image_bytes=345,
    )

    class ReadPage(Capability):
        async def execute(self, plan, invocation, cancel):
            return stored_result

    try:
        record, invocation, _ = await new_record(kernel)
        trace = record["trace_id"]
        call = ToolCall(call_id="call", tool="read_page", arguments={})
        tool = ReadPage(clock)
        result = await kernel.execute(trace, "reader", call, tool, invocation, light=True)
        (inv,) = ledger.rows("invocation")
        assert result.invocation_id == inv["invocation_id"]
        replay = await kernel.execute(trace, "reader", call, tool, invocation, light=True)
        assert replay["invocation_id"] == result.invocation_id
        assert replay["material_first_frames"] == [False, True]
        assert ledger.get("record", trace)["kind"] == "chat"
        row = ledger.get("invocation", inv["invocation_id"])
        assert row["material_first_frames"] == [False, True]
        assert row["result"]["data"] == {"first_frames": "plugin-defined"}
        assert row["asset_ids"] == row["result"]["assets"] == []
        assert ledger.rows("intent") == []
        (audit,) = [r for r in ledger.rows("audit") if r["kind"] == "tool.material_images"]
        assert audit == dict(
            kind="tool.material_images",
            at=ledger.now(),
            trace_id=trace,
            accepted=2,
            rejected=1,
            source_bytes=345,
            first_frames=1,
        )
        # A separate actual delivery product can outlive its temporary material reference.
        with ledger.transaction():
            ledger.audit("service.call", asset_ids=[previous.asset_id])
        if expired:
            clock.advance(24 * 60 * 60)
            ledger.expire_content(1)
            row = ledger.get("invocation", inv["invocation_id"])
            assert row["result"] is None and row["material_first_frames"] == []
            assert ledger_references("invocation", row) == set()
        else:
            from clytie.agent.web_sharing import WebIntent
            from clytie.assets.web_cache import encode
            from clytie.sdk.types import Receipt

            from .test_kernel_ledger import intent

            cached = await store.web_cache.put(first_bytes, "image/png", "page")
            cached_inv, _ = ledger.claim_invocation(
                trace, "reader", call, "cache", timeout=30, schema={}, light=True
            )
            key = cached_inv["invocation_id"]
            assert ledger.finish_invocation(
                key,
                HostedToolResult(
                    **web_result([cached]).model_dump(),
                    cached=True,
                    shareable=True,
                    first_frames=(False,),
                    rejected_images=0,
                    source_image_bytes=len(first_bytes),
                ),
            )
            metadata = dict(
                **encode(cached),
                part_index=0,
                invocation_id=key,
                offset=0,
                url="https://example.test/",
                first_frame=False,
            )
            item = WebIntent(
                **{
                    **intent(ledger, trace).model_dump(),
                    "parts": [dict(type="image", asset=first)],
                },
                web_images=(metadata,),
                payloads=(first_bytes,),
            )
            ledger.register_intents(trace, [item])
            n = ledger.begin_attempt(item.intent_id)
            ledger.record_receipt(
                item.intent_id, n, Receipt(intent_id=item.intent_id, status="sent", at=clock.now())
            )
            (store.web_cache.root / cached.asset_id).unlink()
        stage = tmp_path / "stage"
        capture = await capture_instance(
            home,
            clock,
            stage,
            source_instance_id="fixture",
            epoch="epoch",
            online_ids={cid},
            online=lambda cid, work, epoch: capture_online(owner, work, epoch),
        )
    finally:
        await kernel.bus.drain()
        await host.close()
        runtime.close()
    assert capture["manifest"]["completeness"] == "complete", capture["missing"]
    assert {item["asset_id"] for item in capture["manifest"]["assets"]} == (
        {first.asset_id} if expired else {first.asset_id, second.asset_id}
    )
    target, _ = restore(capture, stage, tmp_path, clock)
    reader = AssetStore(target, clock).bind(cid)
    assert await reader.info(first.asset_id) == previous
    assert await reader.read(first.asset_id) == first_bytes
    restored = Ledger(
        target / "companions" / cid / "ledger/ledger.sqlite3", cid, clock, readonly=True
    )
    try:
        assert restored.get("invocation", inv["invocation_id"]) == row
        if not expired:
            assert restored.get("invocation", key)["web_images"] == [encode(cached)]
            delivered = restored.get("intent", item.intent_id)
            assert delivered["status"] == "sent" and delivered["web_images"] == [metadata]
            assert not AssetStore(target, clock).web_cache.available(cached)
            assert row["result"]["material"]["images"] == [r.model_dump() for r in images]
            from clytie.assets.store import model_image_access

            model = AssetStore(target, clock).bind(cid, "fake-model")
            with model_image_access(cid, "fake-model", images):
                assert await model.read(second.asset_id) == second_bytes
                assert await model.info(first.asset_id) == first
            with pytest.raises(KeyError):
                await reader.read(second.asset_id)
        else:
            with pytest.raises(KeyError):
                await reader.read(second.asset_id)
    finally:
        restored.close()


async def test_version_four_materials_migrate_with_verified_snapshot(tmp_path):
    cid = "companion_a"
    ledger, _, _, clock, _ = fixture(tmp_path / "companions" / cid)
    (inv,) = ledger.rows("invocation")
    legacy = web_result([]).model_dump(mode="json")
    del legacy["material"]["images"]
    inv.pop("material_first_frames", None)
    inv.update(status="ok", finished_at=ledger.now(), result=legacy)
    with ledger.transaction():
        ledger.put("invocation", inv["invocation_id"], inv)
        ledger.db.execute("PRAGMA user_version=4")
    ledger.close()
    runtime = LedgerRuntime(tmp_path, cid, clock)
    try:
        migrated = await runtime.open()
        assert runtime.version() == SCHEMA_VERSION
        assert migrated.rows("invocation") == [{**inv, "material_first_frames": []}]
        (snapshot,) = runtime.snapshots.base.glob(f"4-{SCHEMA_VERSION}-*/snapshot.enc")
        assert "ledger.sqlite3" in runtime.snapshots.read(snapshot)["files"]
    finally:
        runtime.close()
