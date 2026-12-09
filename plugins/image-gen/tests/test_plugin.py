import asyncio
import base64
import importlib.util
import io
import json
import sys
import threading
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from clytie.sdk import CancelToken
from clytie.sdk.immutable import FrozenDict
from clytie.sdk.testing import FakeContext, MockClock, assert_capability_contract
from clytie.sdk.testing.samples import sample_call, sample_invocation
from clytie.sdk.types import CurrentAppearance, Denial, HttpResponse


def test_draw_and_edit_declare_all_four_audiences():
    manifest = json.loads((Path(__file__).parents[1] / "plugin.json").read_text(encoding="utf-8"))
    assert {
        tool["name"]: set(tool["audience"]) for tool in manifest["contributes"]["tools"]
    } == dict.fromkeys(("draw_image", "edit_image"), {"owner", "peer", "member", "stranger"})


def test_manifest_examples_distinguish_draw_from_edit():
    manifest = json.loads((Path(__file__).parents[1] / "plugin.json").read_text(encoding="utf-8"))
    tools = {tool["name"]: tool for tool in manifest["contributes"]["tools"]}
    draw, edit = tools["draw_image"], tools["edit_image"]
    assert draw["examples"] != edit["examples"]
    assert [example["input"] for example in edit["examples"] if example["call"]] == [
        "把刚才那张改成红色",
        "把这张图里的女孩换成你",
    ]
    negatives = {example["input"] for example in edit["examples"] if not example["call"]}
    assert {"重新画一只猫（新画，用 draw_image）", "不要修改刚才那张图"} <= negatives
    assert "修改刚生成的图时用 edit_image" in draw["when_not_to_use"]


def load_plugin():
    path = Path(__file__).parents[1]
    spec = importlib.util.spec_from_file_location(
        "test_image_plugin", path / "plugin.py", submodule_search_locations=[str(path)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def setup(tmp_path):
    module = load_plugin()
    ctx = FakeContext(root=tmp_path, clock=MockClock(), permissions=["assets.write"])
    ctx.config = FrozenDict({"backends": []})
    plugin = module.Plugin()
    await plugin.start(ctx)
    return module, ctx, plugin


async def test_render_service_reads_references_and_returns_product_without_edit_history(tmp_path):
    _, ctx, plugin = await setup(tmp_path)
    inv = sample_invocation()
    token = CancelToken()
    source = await ctx.asset_writer.put(b"sample reference", "image/png", "fictional")

    async def render(prompt, images, size, cancel):
        assert cancel is token
        assert images == [(b"sample reference", "image/png")]
        assert prompt == "fictional scene" and size == "1024x1536"
        return b"sample page", "image/png", {"input_tokens": 7}

    plugin.backends = [SimpleNamespace(render=render)]
    args = {
        "prompt": "fictional scene",
        "size": "1024x1536",
        "references": [source.model_dump(mode="json")],
    }
    result = await plugin.render_service("render", args, SimpleNamespace(cancel=token))
    assert await ctx.assets.read(result["asset"]["asset_id"]) == b"sample page"
    assert result["usage"] == {"input_tokens": 7}
    assert await ctx.storage.get(plugin.history_key(inv)) is None


class FakeBackend:
    def __init__(self, ctx, error=None):
        self.ctx, self.error, self.calls = ctx, error, []

    async def generate(self, prompt, cancel):
        cancel.raise_if_cancelled()
        await self.ctx.clock.sleep(0)
        self.calls.append(prompt)
        if self.error:
            raise self.error
        return b"fictional-image", "image/png"

    async def edit(self, prompt, images, cancel):
        assert images == [(b"fictional-image", "image/png")]
        return await self.generate(prompt, cancel)


@pytest.mark.parametrize("proactive", [False, True])
async def test_tools_contract_edit_only_same_conversation_and_history(tmp_path, proactive):
    _, ctx, plugin = await setup(tmp_path)
    backend = FakeBackend(ctx)
    plugin.backends = [backend]
    call = sample_call().model_copy(update={"arguments": {"prompt": "fictional bird"}})
    inv = sample_invocation()
    if proactive:
        inv = inv.model_copy(update={"actor": None, "origin": "proactive"})
    draw, edit = plugin.create_draw(), plugin.create_edit()
    assert isinstance(await edit.prepare(call, inv), Denial)
    await assert_capability_contract(draw, call, inv)
    await assert_capability_contract(edit, call, inv)
    other = inv.model_copy(
        update={"conversation": inv.conversation.model_copy(update={"conversation_id": "other"})}
    )
    assert isinstance(await edit.prepare(call, other), Denial)
    assert isinstance(await draw.prepare(call.model_copy(update={"arguments": {}}), inv), Denial)
    for _ in range(7):
        result = await draw.execute(await draw.prepare(call, inv), inv, CancelToken())
        assert result.status == "ok" and result.assets
    assert len(await ctx.storage.get(plugin.history_key(inv))) == 5
    await plugin.stop()


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    "code", ["content_refused", "rate_limited", "transient", "quota_exceeded", "invalid_request"]
)
async def test_fallback_only_explicit_refusal(tmp_path, code, fallback):
    module, ctx, plugin = await setup(tmp_path)
    first = FakeBackend(ctx, module.BackendError(code))
    second = FakeBackend(ctx)
    plugin.backends = [first, second]
    plugin.fallback = fallback
    call = sample_call().model_copy(update={"arguments": {"prompt": "fictional"}})
    inv = sample_invocation()
    tool = plugin.create_draw()
    result = await tool.execute(await tool.prepare(call, inv), inv, CancelToken())
    passed = fallback and code == "content_refused"
    assert bool(second.calls) == passed
    assert result.status == ("ok" if passed else "error")
    if not passed:
        assert result.error.code == code and code in result.content


async def test_edit_plan_rechecks_last_image(tmp_path):
    _, ctx, plugin = await setup(tmp_path)
    backend = FakeBackend(ctx)
    plugin.backends = [backend]
    inv, call = (
        sample_invocation(),
        sample_call().model_copy(update={"arguments": {"prompt": "fictional"}}),
    )
    draw, edit = plugin.create_draw(), plugin.create_edit()
    await draw.execute(await draw.prepare(call, inv), inv, CancelToken())
    plan = await edit.prepare(call, inv)
    await ctx.storage.set(plugin.history_key(inv), [{"asset_id": "b" * 64}])
    result = await edit.execute(plan, inv, CancelToken())
    assert result.error.code == "invalid_request" and len(backend.calls) == 1


@pytest.mark.parametrize("colors", [["blue"], ["orange", "green", "blue", "red"]])
@pytest.mark.parametrize("options", [{}, {"with_self": False}])
async def test_edit_chat_images_preserves_order_and_result_can_be_edited(tmp_path, colors, options):
    _, ctx, plugin = await setup(tmp_path)
    call = sample_call().model_copy(
        update={"arguments": {"prompt": "fictional composition", **options}}
    )
    sources = []
    payloads = []
    for color in colors:
        stream = io.BytesIO()
        Image.new("RGB", (2, 3), color).save(stream, format="PNG")
        payloads.append((stream.getvalue(), "image/png"))
        sources.append(await ctx.asset_writer.put(stream.getvalue(), "image/png", "fictional"))
    product = io.BytesIO()
    Image.new("RGB", (5, 5), "white").save(product, format="PNG")
    seen = []

    async def edit(prompt, images, cancel, *, named=False):
        assert prompt == "fictional composition"
        seen.append((images, named))
        return product.getvalue(), "image/png"

    plugin.backends = [SimpleNamespace(edit=edit)]
    tool = plugin.create_edit()
    inv = sample_invocation()
    with_images = inv.model_copy(update={"images": sources})
    selected = call.model_copy(
        update={"arguments": {**call.arguments, "images": list(range(1, len(sources) + 1))}}
    )
    for invocation, request in ((with_images, selected), (inv, call)):
        plan = await tool.prepare(request, invocation)
        result = await tool.execute(plan, invocation, CancelToken())
        assert result.status == "ok"
    assert seen == [(payloads, True), ([(product.getvalue(), "image/png")], False)]


def test_edit_image_declares_chat_inputs_and_describes_recent_fallback():
    manifest = json.loads((Path(__file__).parents[1] / "plugin.json").read_bytes())
    draw, edit = manifest["contributes"]["tools"]
    assert "media.inbound.read" in manifest["permissions"] and "image_input" not in draw
    assert edit["image_input"] == {"max": 4}
    assert edit["ability"] == {
        "name": "改图",
        "text": "按要求修改聊天里的图片，也能参考几张图画新的",
        "note": "一张可能要等一两分钟",
    }
    for section in ("参考几张图", "images", "最近画的一张", "用编号写清楚"):
        assert section in edit["description"]


def encoded_picture(fmt, size=(3, 5), color="blue", **options):
    with Image.new("RGB", size, color) as image, io.BytesIO() as output:
        image.save(output, format=fmt, **options)
        return output.getvalue()


async def edit_with_fake_http(tmp_path):
    module, ctx, plugin = await setup(tmp_path)
    requests, credentials = [], []
    product = base64.b64encode(encoded_picture("PNG", color="purple")).decode()

    async def request(method, url, **kwargs):
        assert method == "POST" and url.endswith("/images/edits")
        requests.append(kwargs)
        return HttpResponse(
            status=200, headers={}, body=json.dumps({"data": [{"b64_json": product}]}).encode()
        )

    async def read(reference):
        credentials.append(reference)
        return "fictional-value"

    ctx.http, ctx.credentials = SimpleNamespace(request=request), SimpleNamespace(read=read)
    plugin.backends = [module.OpenAIBackend(ctx, {"model": "fictional", "api_key_ref": "fixture"})]
    return plugin, requests, credentials


async def prepare_selection(plugin, pictures, numbers):
    refs = [await plugin.ctx.asset_writer.put(data, media, "fixture") for data, media in pictures]
    call = sample_call().model_copy(
        update={"arguments": {"prompt": "fictional edit", "images": numbers}}
    )
    inv = sample_invocation().model_copy(update={"images": refs})
    tool = plugin.create_edit()
    return tool, await tool.prepare(call, inv), inv


async def test_named_static_gif_becomes_png_and_other_formats_keep_bytes_and_order(tmp_path):
    plugin, requests, credentials = await edit_with_fake_http(tmp_path)
    pictures = [
        (encoded_picture(fmt), media)
        for fmt, media in (
            ("WEBP", "image/webp"),
            ("GIF", "image/gif"),
            ("JPEG", "image/jpeg"),
            ("PNG", "image/png"),
        )
    ]
    tool, plan, inv = await prepare_selection(plugin, pictures, [9, 3, 27, 11])
    result = await tool.execute(plan, inv, CancelToken())
    assert result.status == "ok" and len(credentials) == 1
    (request,) = requests
    envelope = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: "
        + request["headers"]["Content-Type"].encode()
        + b"\r\n\r\n"
        + request["body"]
    )
    files = [
        (p.get_payload(decode=True), p.get_content_type())
        for p in envelope.iter_parts()
        if p.get_param("name", header="Content-Disposition") == "image[]"
    ]
    assert len(files) == 4 and files[0] == pictures[0] and files[2:] == pictures[2:]
    data, media = files[1]
    with Image.open(io.BytesIO(data)) as converted:
        assert media == "image/png" and converted.format == "PNG"
        assert converted.size == (3, 5) and converted.convert("RGB").getpixel((0, 0)) == (0, 0, 255)
    assert request["timeout_s"] == 120


async def test_named_large_png_keeps_bytes_and_separate_recent_edit_and_render_limits(tmp_path):
    plugin, requests, credentials = await edit_with_fake_http(tmp_path)
    data = encoded_picture("PNG", size=(2048, 2048), compress_level=0)
    assert 10 * 1024**2 < len(data) < 20 * 1024**2
    tool, plan, inv = await prepare_selection(plugin, [(data, "image/png")], [26])
    result = await tool.execute(plan, inv, CancelToken())
    assert result.status == "ok" and data in requests[0]["body"]
    assert requests[0]["timeout_s"] == 120

    # The existing history route still applies its own 10 MiB input limit.
    recent = sample_invocation()
    await plugin.ctx.storage.set(plugin.history_key(recent), [inv.images[0].model_dump()])
    call = sample_call().model_copy(update={"arguments": {"prompt": "fictional edit"}})
    result = await tool.execute(await tool.prepare(call, recent), recent, CancelToken())
    assert result.error.code == "invalid_request" and "#" not in result.content
    assert len(requests) == len(credentials) == 1

    response = await plugin.render_service(
        "render",
        {
            "prompt": "fictional page",
            "size": "1024x1024",
            "references": [inv.images[0].model_dump()],
        },
        SimpleNamespace(cancel=CancelToken()),
    )
    assert "asset" in response and len(requests) == len(credentials) == 2
    assert requests[1]["timeout_s"] == 300 and data in requests[1]["body"]


@pytest.mark.parametrize("failure", ["equal", "above", "gif_conversion", "gif_output"])
async def test_local_named_edit_failure_reports_source_number_without_http(
    tmp_path, monkeypatch, failure
):
    plugin, requests, credentials = await edit_with_fake_http(tmp_path)
    backend = sys.modules[plugin.backends[0].__class__.__module__]
    assert backend.NAMED_IMAGE_LIMIT_BYTES == 50_000_000
    good = (encoded_picture("PNG", (1, 1)), "image/png")
    if failure == "gif_conversion":
        bad = (encoded_picture("GIF")[:10], "image/gif")
    elif failure == "gif_output":
        bad = (encoded_picture("GIF", (12, 12)), "image/gif")
        # A full RGBA PNG of this image is larger than the small indexed GIF.
        monkeypatch.setattr(backend, "NAMED_IMAGE_LIMIT_BYTES", max(len(good[0]), len(bad[0])) + 1)
    else:
        bad = (encoded_picture("PNG", (16, 16), compress_level=0), "image/png")
        limit = len(bad[0]) if failure == "equal" else len(bad[0]) - 1
        monkeypatch.setattr(backend, "NAMED_IMAGE_LIMIT_BYTES", limit)
    tool, plan, inv = await prepare_selection(plugin, [good, bad], [12, 37])
    result = await tool.execute(plan, inv, CancelToken())
    assert result.status == "error" and result.error.code == "invalid_request"
    assert "#37" in result.content and "#37" in result.error.message
    assert not credentials and not requests
    assert await plugin.ctx.storage.get(plugin.history_key(inv)) is None


async def test_cancel_during_gif_conversion_keeps_event_loop_available_and_skips_http(
    tmp_path, monkeypatch
):
    plugin, requests, credentials = await edit_with_fake_http(tmp_path)
    backend = sys.modules[plugin.backends[0].__class__.__module__]
    convert = backend._gif_to_png
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    token = CancelToken()

    def pause_conversion(data, cancel):
        assert threading.get_ident() != loop_thread and cancel is token
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        return convert(data, cancel)

    monkeypatch.setattr(backend, "_gif_to_png", pause_conversion)
    tool, plan, inv = await prepare_selection(plugin, [(encoded_picture("GIF"), "image/gif")], [8])
    task = asyncio.create_task(tool.execute(plan, inv, token))
    waiter = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait((task, waiter), return_when=asyncio.FIRST_COMPLETED)
        assert waiter in done
        token.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not requests and not credentials
    finally:
        release.set()
        waiter.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)


async def test_render_limit_independent_of_serial_draw_and_edit(tmp_path):
    _, ctx, plugin = await setup(tmp_path)
    release_pages = asyncio.Event()
    release_edit = asyncio.Event()
    active_pages = set()
    calls = []

    class Backend(FakeBackend):
        async def render(self, prompt, images, size, cancel):
            active_pages.add(prompt)
            calls.append(prompt)
            try:
                await release_pages.wait()
                return b"fictional-page", "image/png", {}
            finally:
                active_pages.remove(prompt)

        async def edit(self, prompt, images, cancel):
            calls.append("edit")
            await release_edit.wait()
            return images[0]

    backend = Backend(ctx)
    plugin.backends = [backend]
    inv = sample_invocation()
    call = sample_call().model_copy(update={"arguments": {"prompt": "fictional"}})
    draw, edit = plugin.create_draw(), plugin.create_edit()
    plan = await draw.prepare(call, inv)
    assert (await draw.execute(plan, inv, CancelToken())).status == "ok"
    backend.calls.clear()
    edit_plan = await edit.prepare(call, inv)

    def render(index, token):
        args = {"prompt": f"page-{index}", "size": "1024x1536"}
        return asyncio.create_task(
            plugin.render_service("render", args, SimpleNamespace(cancel=token))
        )

    tokens = [CancelToken() for _ in range(6)]
    pages = [render(i, token) for i, token in enumerate(tokens)]
    editing = asyncio.create_task(edit.execute(edit_plan, inv, CancelToken()))
    drawing = asyncio.create_task(draw.execute(plan, inv, CancelToken()))
    try:
        await ctx.clock.drain()
        assert len(active_pages) == 4
        assert calls.count("edit") == 1 and not backend.calls

        tokens[4].cancel()
        pages[1].cancel()
        await ctx.clock.drain()
        assert pages[4].cancelled() and pages[1].cancelled()
        assert active_pages == {"page-0", "page-2", "page-3", "page-5"}
        assert "page-4" not in calls

        release_edit.set()
        await ctx.clock.drain()
        assert editing.result().status == drawing.result().status == "ok"
        assert backend.calls == ["fictional"]
        assert len(active_pages) == 4
    finally:
        release_edit.set()
        release_pages.set()
        results = await asyncio.gather(*pages, editing, drawing, return_exceptions=True)
    assert all("asset" in results[index] for index in (0, 2, 3, 5))


@pytest.mark.parametrize("error", [TimeoutError(), OSError()])
async def test_render_timeout_is_transient_without_retry_or_fallback(tmp_path, error):
    module, ctx, plugin = await setup(tmp_path)
    calls = []

    async def request(method, url, **kwargs):
        calls.append(kwargs["timeout_s"])
        raise error

    async def read(ref):
        return "fictional-value"

    ctx.http = SimpleNamespace(request=request)
    ctx.credentials = SimpleNamespace(read=read)
    config = {"model": "fictional", "api_key_ref": "fictional"}
    plugin.backends = [module.OpenAIBackend(ctx, config), module.OpenAIBackend(ctx, config)]
    plugin.fallback = True
    result = await plugin.render_service(
        "render",
        {"prompt": "fictional", "size": "1024x1536"},
        SimpleNamespace(cancel=CancelToken()),
    )
    assert result == {"error": "transient"}
    assert calls == [300]


async def set_profile(ctx, count, description="fictional portrait"):
    refs = [
        await ctx.asset_writer.put(f"reference-{i}".encode(), "image/png", "fixture")
        for i in range(count)
    ]

    async def current():
        return CurrentAppearance(description=description, references=refs)

    ctx.appearance = SimpleNamespace(current=current)
    return refs


@pytest.mark.parametrize("limit,available,expected", [(1, 4, 1), (2, 4, 2), (4, 4, 4), (4, 2, 2)])
@pytest.mark.parametrize("source", ["draw", "chat", "recent"])
async def test_self_order_prompt_history_and_audit(tmp_path, limit, available, expected, source):
    module, ctx, plugin = await setup(tmp_path)
    ctx.config = FrozenDict({"backends": [], "self_references": limit})
    await plugin.start(ctx)
    await set_profile(ctx, available)
    tool = plugin.create_draw() if source == "draw" else plugin.create_edit()
    inv = sample_invocation()
    args = {"prompt": "fictional task", "with_self": True}
    originals = []
    key = plugin.history_key(inv)
    if source != "draw":
        count = 4 if source == "chat" else 1
        originals = [(f"base-{i}".encode(), "image/png") for i in range(count)]
        bases = [await ctx.asset_writer.put(data, media, "fixture") for data, media in originals]
        if source == "chat":
            inv = inv.model_copy(update={"images": bases})
            args["images"] = [8, 2, 5, 3]
        else:
            await ctx.storage.set(key, [bases[0].model_dump(mode="json")])

    async def edit(prompt, images, cancel, *, named):
        assert named
        assert images == originals + [
            (f"reference-{i}".encode(), "image/png") for i in range(expected)
        ]
        offset = len(originals)
        span = str(offset + 1) if expected == 1 else f"{offset + 1}–{offset + expected}"
        assert f"第 {span} 张是这个角色的形象参考。" in prompt
        if originals:
            span = "1" if offset == 1 else f"1–{offset}"
            assert prompt.startswith(f"第 {span} 张是要修改或参考的图。")
        assert (module.self_reference.EDIT_GUIDANCE in prompt) == bool(originals)
        assert (
            module.self_reference.CLOTHING in prompt
            and module.self_reference.REFERENCE_USE in prompt
        )
        guidance = "参考图展示的是这个角色没有遮挡时的样子。在新画面里按服装、姿势和视角自然遮挡，遵循透视和物理：穿在外面的衣服会盖住身上的特征，被盖住的地方把衣服撑起，有开口才露出来。"
        assert prompt.count(guidance) == 1
        assert f"{module.self_reference.REFERENCE_USE}\n{guidance}\n" in prompt
        assert prompt.endswith("这个角色的外貌描述：fictional portrait\nfictional task")
        return b"result", "image/png"

    plugin.backends = [SimpleNamespace(edit=edit)]
    call = sample_call().model_copy(update={"arguments": args})
    result = await tool.execute(await tool.prepare(call, inv), inv, CancelToken())
    assert result.status == "ok"
    (product,) = result.assets
    history = await ctx.storage.get(key)
    assert [r["asset_id"] for r in history] == (
        [bases[0].asset_id] if source == "recent" else []
    ) + [product.asset_id]
    assert ctx.log.entries == [
        ("info", "image_gen.references", {"with_self": True, "reference_count": expected})
    ]


@pytest.mark.parametrize(
    "case",
    [
        "default",
        "false",
        "description_only",
        "no_description",
        "denied",
        "empty",
        "unreadable",
        "oversized",
    ],
)
async def test_self_optional_inputs_and_failures(tmp_path, monkeypatch, case):
    module, ctx, plugin = await setup(tmp_path)
    args = {"prompt": "fictional"}
    if case != "default":
        args["with_self"] = case != "false"
    if case not in {"default", "false", "denied"}:
        await set_profile(
            ctx,
            int(case not in {"description_only", "empty"}),
            "" if case in {"no_description", "empty"} else "fixture",
        )
    if case == "oversized":
        monkeypatch.setattr(
            sys.modules[module.OpenAIBackend.__module__],
            "NAMED_IMAGE_LIMIT_BYTES",
            len(b"reference-0"),
        )
    if case == "unreadable":

        async def unreadable(ref):
            raise OSError("private detail")

        ctx.assets.read = unreadable
    backend = FakeBackend(ctx)

    async def edit(prompt, images, cancel, *, named):
        assert images == [(b"reference-0", "image/png")]
        return await backend.generate(prompt, cancel)

    backend.edit = edit
    plugin.backends = [backend]
    call = sample_call().model_copy(update={"arguments": args})
    tool, inv = plugin.create_draw(), sample_invocation()
    plan = await tool.prepare(call, inv)
    if case == "denied":
        assert isinstance(plan, Denial) and plan.reason_code == "permission_denied"
        assert plan.message_for_model == module.self_reference.NO_PERMISSION and not backend.calls
        return
    result = await tool.execute(plan, inv, CancelToken())
    if case in {"empty", "unreadable", "oversized"}:
        assert result.error.code == "invalid_request" and not backend.calls
        assert result.content == (
            module.self_reference.NO_APPEARANCE
            if case == "empty"
            else module.self_reference.LOAD_FAILED
        )
        assert await ctx.storage.get(plugin.history_key(inv)) is None
    elif case == "description_only":
        assert backend.calls == ["这个角色的外貌描述：fixture\nfictional"]
    elif case == "no_description":
        assert "这个角色的外貌描述" not in backend.calls[0]
    else:
        assert backend.calls == ["fictional"]


async def test_cancel_during_self_reference_read(tmp_path):
    _, ctx, plugin = await setup(tmp_path)
    await set_profile(ctx, 1)
    entered = asyncio.Event()

    async def read(ref):
        entered.set()
        await asyncio.Future()

    ctx.assets.read = read
    tool, inv, token = plugin.create_draw(), sample_invocation(), CancelToken()
    call = sample_call().model_copy(update={"arguments": {"with_self": True, "prompt": "fixture"}})
    work = asyncio.create_task(tool.execute(await tool.prepare(call, inv), inv, token))
    await ctx.clock.drain()
    assert entered.is_set()
    token.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert await ctx.storage.get(plugin.history_key(inv)) is None


@pytest.mark.parametrize("value", [0, 5, True, "2", 2.5])
async def test_self_reference_config_rejects_invalid_limit(tmp_path, value):
    manifest = json.loads((Path(__file__).parents[1] / "plugin.json").read_bytes())
    references = manifest["config"]["properties"]["self_references"].copy()
    assert references.pop("x-ui")["unit"] == "张"
    assert references == {
        "type": "integer",
        "minimum": 1,
        "maximum": 4,
        "default": 2,
    }
    _, ctx, plugin = await setup(tmp_path)
    assert plugin.self_references == 2
    ctx.config = FrozenDict({"backends": [], "self_references": value})
    with pytest.raises(ValueError, match="self_references"):
        await plugin.start(ctx)
