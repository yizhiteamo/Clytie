"""网页资料只接受当前工具写入的图片。图片样本均由测试生成。"""

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from clytie.agent.vision import ImageFetcher, normalize_image
from clytie.sdk import CancelToken
from clytie.sdk.testing import MockClock
from clytie.sdk.testing.context_fakes import FakeHttp
from clytie.sdk.testing.samples import sample_call, sample_invocation
from clytie.sdk.types import ToolResult

from .host_helpers import ROOT, enable, host, plugin
from .test_invocation_services import SOURCE_WITH_TOOL


def image_bytes(fmt="PNG", *, animated=False, size=(2, 2)):
    with BytesIO() as output, Image.new("RGB", size, "red") as first:
        with Image.new("RGB", size, "blue") as second:
            options = dict(save_all=True, append_images=[second]) if animated else {}
            first.save(output, format=fmt, **options)
        return output.getvalue()


@pytest.mark.parametrize("static_only", [False, True])
def test_existing_inbound_and_product_png_policy_is_preserved(static_only):
    raw = image_bytes(animated=True)
    checked = normalize_image(raw, len(raw), static_only=static_only)
    assert checked.data == raw and not checked.first_frame


async def setup_host(tmp_path, *, sdk=">=0.31,<1", writer=True, limit=1024):
    declaration = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_text("utf-8"))[
        "contributes"
    ]["tools"][0]
    plugin(
        tmp_path,
        "page-reader",
        SOURCE_WITH_TOOL,
        requires={"sdk": sdk},
        permissions=["network.public", *(["assets.write"] if writer else [])],
        contributes={"tools": [dict(declaration, name="read_page", factory="tool", light=True)]},
    )
    clock = MockClock()
    http = FakeHttp(clock)
    h = host(tmp_path, clock=clock, backends=lambda cid, pid: {"http": http})
    runtime = await enable(h, "page-reader")
    h.service_agents["companion_a"] = SimpleNamespace(image_fetcher=ImageFetcher(clock, limit))
    return h, runtime.plugin, http


def page(plan, images, *, text="page text"):
    return ToolResult(
        call_id=plan.data["call_id"],
        status="ok",
        content="图片统计\n" + text,
        data={},
        material=dict(title="fiction", text=text, url="https://example.invalid/", images=images),
    )


async def invoke(h, *, call_id="first", cancel=None):
    call = sample_call().model_copy(update={"tool": "read_page", "call_id": call_id})
    return await h.execute_tool(
        "companion_a", call.tool, call, sample_invocation(), cancel or CancelToken()
    )


@pytest.mark.parametrize(
    "case", ["previous", "concurrent", "foreign", "forged", "without_permission", "old_sdk"]
)
async def test_provenance_invalidates_the_entire_page(tmp_path, case):
    h, reader, _ = await setup_host(
        tmp_path,
        writer=case != "without_permission",
        sdk=">=0.25,<1" if case == "old_sdk" else ">=0.31,<1",
    )
    ready, finish = asyncio.Event(), asyncio.Event()
    pixels = image_bytes()
    saved = []
    other = await h.asset_store.put("companion_a", b"other source", "image/png", "another-plugin")

    async def execute(plan, inv, cancel):
        if plan.data["call_id"] == "other":
            saved.append(await reader.ctx.asset_writer.put(pixels, "image/png", "tool"))
            ready.set()
            await finish.wait()
            return page(plan, [])
        if case in {"foreign", "without_permission"}:
            return page(plan, [other])
        if case in {"previous", "concurrent"}:
            return page(plan, saved)
        ref = await reader.ctx.asset_writer.put(pixels, "image/png", "tool")
        if case == "forged":
            ref = ref.model_copy(update={"origin": "untrusted metadata"})
        return page(plan, [ref])

    reader.run_tool = execute
    pending = None
    try:
        if case in {"previous", "concurrent"}:
            pending = asyncio.create_task(invoke(h, call_id="other"))
            await ready.wait()
            if case == "previous":
                finish.set()
                await pending
        result = await invoke(h)
        assert result.status == "error" and result.material is None
    finally:
        finish.set()
        if pending:
            await pending
        await h.close()


@pytest.mark.parametrize("format", ["GIF", "WEBP", "PNG"])
async def test_decode_applies_header_pixels_and_budget_and_preserves_valid_order(
    tmp_path, monkeypatch, format
):
    h, reader, _ = await setup_host(tmp_path, limit=1000)
    monkeypatch.setattr("clytie.agent.vision.MAX_IMAGE_PIXELS", 8)
    source = [
        image_bytes(format, animated=True),
        b"not a picture",
        image_bytes(),
        image_bytes(size=(3, 3)),
        b"oversize" * 200,
    ]

    async def execute(plan, inv, cancel):
        refs = [await reader.ctx.asset_writer.put(raw, "text/plain", "tool") for raw in source]
        return page(plan, refs)

    reader.run_tool = execute
    try:
        result = await invoke(h)
        assert result.status == "ok"
        assert len(result.material.images) == 2
        assert result.first_frames == (True, False)
        assert result.source_image_bytes == sum(map(len, source)) and result.rejected_images == 3
        assert "有 3 张图没能加载" in result.content and not result.assets
        assert "随资料附上 2 张" in result.content and "解码" in result.content
        assert [ref.media_type for ref in result.material.images] == ["image/png", "image/png"]
        store = h.asset_store
        first = result.material.images[0]
        assert not store.registry_path.exists()
        raw = store.web_cache.read(first)
        with Image.open(BytesIO(raw)) as decoded:
            assert decoded.n_frames == 1
            red, green, blue = decoded.convert("RGB").getpixel((0, 0))
            assert red > 245 and green < 10 and blue < 10
        assert "first_frames" not in result.model_dump()
    finally:
        await h.close()


async def test_frame_write_timeout_does_not_consume_the_remaining_page(tmp_path, monkeypatch):
    h, reader, _ = await setup_host(tmp_path)
    cache = h.asset_store.web_cache
    put = cache.put
    good = image_bytes()

    async def fail_frame(*args, source=None):
        if source:
            raise TimeoutError("synthetic write timeout")
        return await put(*args)

    async def execute(plan, inv, cancel):
        gif = await reader.ctx.asset_writer.put(
            image_bytes("GIF", animated=True), "image/gif", "tool"
        )
        png = await reader.ctx.asset_writer.put(good, "image/png", "tool")
        return page(plan, [gif, png])

    monkeypatch.setattr(cache, "put", fail_frame)
    reader.run_tool = execute
    try:
        start = h.clock.monotonic()
        result = await invoke(h)
        assert h.clock.monotonic() == start and result.status == "ok"
        assert "首帧写入失败" in result.content and "随资料附上 1 张" in result.content
        assert result.material.text == "page text" and result.rejected_images == 1
        (ref,) = result.material.images
        assert cache.read(ref) == good and result.first_frames == (False,)
    finally:
        await h.close()


async def test_equal_image_downloads_keep_their_own_request_urls(tmp_path):
    h, reader, http = await setup_host(tmp_path, limit=301)
    http.response = http.response.model_copy(update={"body": image_bytes()})
    first, second = "https://example.invalid/first", "https://example.invalid/second"

    async def other_download():
        response = await reader.ctx.http.request("GET", second, headers={"Accept": "image/*"})
        return await reader.ctx.asset_writer.put(response.body, "image/png", "tool")

    async def execute(plan, inv, cancel):
        response = await reader.ctx.http.request("GET", first, max_bytes=6000)
        other = await asyncio.create_task(other_download())
        copy = memoryview(response.body).tobytes()
        assert copy is not response.body
        own = await reader.ctx.asset_writer.put(copy, "image/png", "tool")
        return page(plan, [own, other])

    reader.run_tool = execute
    try:
        result = await invoke(h)
        assert [(r[1], r[-1]) for r in http.requests] == [(first, 6000), (second, 20 * 1024 * 1024)]
        assert result.image_urls == (first, second)
        assert "image_urls" not in result.model_dump()
    finally:
        await h.close()


async def test_only_public_image_get_uses_vision_download_limit(tmp_path):
    h, reader, http = await setup_host(tmp_path, limit=301)

    async def execute(plan, inv, cancel):
        for headers, maximum in (
            ({"Accept": "text/html"}, 6000),
            ({"Accept": "image/png, image/jpeg"}, None),
            ({"accept": "image/webp"}, 100),
            ({}, 4000),
        ):
            await reader.ctx.http.request(
                "GET", "https://example.invalid/", headers=headers, max_bytes=maximum
            )
        return page(plan, [])

    reader.run_tool = execute
    try:
        assert (await invoke(h)).status == "ok"
        assert [request[-1] for request in http.requests] == [6000, 301, 100, 4000]
    finally:
        await h.close()


@pytest.mark.parametrize("reason", ["deadline", "user", "shutdown"])
async def test_decode_deadline_preserves_page_but_external_cancel_discards_it(
    tmp_path, monkeypatch, reason
):
    h, reader, _ = await setup_host(tmp_path)
    fetcher = h.material_image_fetcher("companion_a")
    started = asyncio.Event()
    cancel = CancelToken()
    inspect = fetcher.inspect_outgoing
    calls = 0

    async def inspect_or_queue(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return await inspect(*args, **kwargs)
        async with fetcher.slots, fetcher.slots:
            started.set()
            return await inspect(*args, **kwargs)

    async def execute(plan, inv, cancel):
        refs = [
            await reader.ctx.asset_writer.put(image_bytes(size=(width, 1)), "image/png", "tool")
            for width in (1, 2, 3)
        ]
        return page(plan, refs)

    reader.run_tool = execute
    try:
        monkeypatch.setattr(fetcher, "inspect_outgoing", inspect_or_queue)
        pending = asyncio.create_task(invoke(h, cancel=cancel))
        await started.wait()
        await h.clock.drain()
        assert not pending.done()
        cancel.cancel(reason)
        result = await pending
        if reason == "deadline":
            assert result.status == "ok" and result.material.text == "page text"
            assert len(result.material.images) == 1 and "有 2 张图没能加载" in result.content
        else:
            assert result.status == "cancelled" and not result.material
    finally:
        await h.close()


@pytest.mark.parametrize("sdk", [">=0.25,<1", ">=0.31,<1"])
async def test_text_only_reader_keeps_original_http_budget_without_asset_permission(tmp_path, sdk):
    h, reader, http = await setup_host(tmp_path, sdk=sdk, writer=False)

    async def execute(plan, inv, cancel):
        await reader.ctx.http.request(
            "GET", "https://example.invalid/", headers={"Accept": "image/png"}, max_bytes=1500
        )
        return ToolResult(
            call_id=plan.data["call_id"],
            status="ok",
            content="old page",
            data={},
            material=dict(title="fiction", text="old page", url="https://example.invalid/"),
        )

    reader.run_tool = execute
    try:
        result = await invoke(h)
        assert result.status == "ok" and not result.material.images
        assert http.requests[0][-1] == 1500
    finally:
        await h.close()


@pytest.mark.parametrize("separate_summary", [False, True])
async def test_material_truncation_preserves_tool_statistics_and_rejections(
    tmp_path, separate_summary
):
    from clytie.agent.service import Capability
    from clytie.sdk.types import Plan

    h, reader, _ = await setup_host(tmp_path)

    async def execute(plan, inv, cancel):
        ref = await reader.ctx.asset_writer.put(b"bad image", "image/png", "tool")
        result = page(plan, [ref], text="文" * 100)
        return result.model_copy(update={"content": "工具摘要"}) if separate_summary else result

    reader.run_tool = execute
    try:
        reg = next(reg for reg in h.registrations("companion_a", "tool") if reg.key == "read_page")
        capability = Capability(h, "companion_a", reg, material_budget=40)
        plan = Plan(summary="test", heavy=False, data={"call_id": "test"})
        result = await capability.execute(plan, sample_invocation(), CancelToken())
        if not separate_summary:
            assert result.content.startswith("图片统计\n")
        assert result.content.endswith("有 1 张图没能加载")
        assert len(result.content) <= 40
        assert len(result.material.text) == 40
        assert result.material.text.endswith("[已截断]") and result.rejected_images == 1
    finally:
        await h.close()


@pytest.mark.parametrize("entry", ["host", "capability"])
async def test_prepare_write_belongs_to_same_call(tmp_path, entry):
    from clytie.agent.service import Capability
    from clytie.sdk.types import Plan

    h, reader, _ = await setup_host(tmp_path)

    async def prepare(call, inv):
        ref = await reader.ctx.asset_writer.put(image_bytes(), "image/png", "prepare")
        return Plan(
            summary="page", heavy=False, data={"call_id": call.call_id, "ref": ref.model_dump()}
        )

    async def execute(plan, inv, cancel):
        return page(plan, [plan.data["ref"]])

    reader.prepare, reader.run_tool = prepare, execute
    try:
        if entry == "host":
            result = await invoke(h)
        else:
            reg = next(
                reg for reg in h.registrations("companion_a", "tool") if reg.key == "read_page"
            )
            capability = Capability(h, "companion_a", reg)
            inv = sample_invocation()
            plan = await capability.prepare(
                sample_call().model_copy(update={"tool": "read_page"}), inv
            )
            result = await capability.execute(plan, inv, CancelToken())
        assert result.status == "ok" and len(result.material.images) == 1
    finally:
        await h.close()


@pytest.mark.parametrize("outcome", ["concurrent", "denied", "cancelled", "late"])
async def test_other_calls_cannot_reuse_prepare_writes(tmp_path, outcome):
    from clytie.sdk.types import Denial, Plan

    h, reader, _ = await setup_host(tmp_path)
    saved = []
    ready, release = asyncio.Event(), asyncio.Event()
    pending = None
    writer = None

    async def prepare(call, inv):
        nonlocal writer
        if call.call_id == "source":

            async def write():
                if outcome == "late":
                    await release.wait()
                saved.append(
                    await reader.ctx.asset_writer.put(image_bytes(), "image/png", "prepare")
                )
                ready.set()

            writer = asyncio.create_task(write())
            if outcome != "late":
                await writer
                if outcome == "concurrent":
                    await release.wait()
                if outcome == "denied":
                    return Denial(reason_code="denied", message_for_model="denied")
                if outcome == "cancelled":
                    await release.wait()
        return Plan(summary="page", heavy=False, data={"call_id": call.call_id})

    async def execute(plan, inv, cancel):
        if outcome == "late":
            release.set()
            # The prepare frame has closed. A late write can itself be denied.
            await writer
        return page(plan, saved)

    reader.prepare, reader.run_tool = prepare, execute
    try:
        pending = asyncio.create_task(invoke(h, call_id="source"))
        if outcome == "late":
            assert (await pending).status == "error"
            assert not saved and isinstance(writer.exception(), PermissionError)
        else:
            await ready.wait()
            if outcome == "cancelled":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            elif outcome == "denied":
                assert (await pending).status == "denied"
            assert (await invoke(h, call_id="unrelated")).status == "error"
    finally:
        release.set()
        await asyncio.gather(*(task for task in (pending, writer) if task), return_exceptions=True)
        await h.close()


async def test_cache_retention_and_pinned_capacity(tmp_path):
    from clytie.assets import AssetStore
    from clytie.sdk.context import ServiceUnavailable

    clock = MockClock()
    cache = AssetStore(tmp_path, clock).web_cache
    cache.configure({"max_bytes": 6, "retention_days": 1})
    first = await cache.put(b"abc", "image/png", "test")
    with cache.reply():
        second = await cache.put(b"abc", "image/png", "test")
        assert first.asset_id != second.asset_id
        with pytest.raises(ServiceUnavailable):
            await cache.put(b"too big", "image/png", "test")
        assert cache.available(first)
        clock.advance(24 * 60 * 60)
        assert not cache.available(second)
        third = await cache.put(b"def", "image/png", "test")
        with pytest.raises(ServiceUnavailable):
            await cache.put(b"g", "image/png", "test")
        cache.configure({"max_bytes": 6, "retention_days": 2})
        assert cache.read(second) == b"abc" and not cache.available(first)
    await cache.put(b"xyz", "image/png", "test")
    assert not cache.available(second)
    assert AssetStore(tmp_path, clock).web_cache.read(third) == b"def"
