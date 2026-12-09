import asyncio
import hashlib
import importlib.util
import io
import json
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator
from PIL import Image, ImageFont, PngImagePlugin

from clytie.sdk import CancelToken
from clytie.sdk.testing import FakeContext, MockClock
from clytie.sdk.testing.helpers import checkpoint
from clytie.sdk.testing.samples import sample_conversation, sample_invocation
from clytie.sdk.types import Denial, ToolCall

ROOT = Path(__file__).parents[1]


@pytest.fixture
async def comic(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "fictional_comic", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    ctx = FakeContext(root=tmp_path, clock=MockClock(), permissions=["assets.write"])
    ctx.uploads = Uploads()
    ctx.appearance = SimpleNamespace(current=empty_appearance)
    renderer = Renderer(ctx)
    ctx.services = {"image.render": renderer}
    plugin = module.Plugin()
    await plugin.start(ctx)
    return plugin, ctx, renderer


async def empty_appearance():
    return SimpleNamespace(description="", references=[])


def png(color="blue", size=(24, 36)):
    output = io.BytesIO()
    with Image.new("RGB", size, color) as img:
        meta = PngImagePlugin.PngInfo()
        meta.add_text("fictional", "strip this metadata")
        img.save(output, format="PNG", pnginfo=meta)
    return output.getvalue()


class Renderer:
    def __init__(self, ctx):
        self.ctx, self.requests, self.fail_on = ctx, [], 0

    async def call(self, method, args):
        assert method == "render"
        self.requests.append(args)
        if self.fail_on == len(self.requests):
            return {"error": "rate_limited"}
        data = png("blue" if len(self.requests) == 1 else "red")
        ref = await self.ctx.asset_writer.put(data, "image/png", "image-gen")
        return {"asset": ref.model_dump(mode="json")}


class Uploads(dict):
    async def read(self, key):
        return self[key]

    async def release(self, key):
        self.pop(key)


def panel(characters=()):
    return {
        "characters": list(characters),
        "scene": "虚构花园里开出一朵蓝花",
        "dialogue": [{"speaker": role, "text": "花开了"} for role in characters],
        "sfx": "叮",
    }


def arguments(*panels):
    return {"title": "蓝花", "pages": [{"panels": [p]} for p in panels]}


async def draw(plugin, args, cancel=None, *, conversation=None):
    tool, inv = plugin.create_draw(), sample_invocation()
    if conversation is not None:
        inv = inv.model_copy(update={"conversation": conversation})
    call = ToolCall(call_id="fake-comic", tool="draw_comic", arguments=args)
    plan = await tool.prepare(call, inv)
    if isinstance(plan, Denial):
        return plan
    return await tool.execute(plan, inv, cancel or CancelToken())


def character(**overrides):
    return {
        "character_id": "sprout",
        "name": "嫩芽",
        "description": "蓝色花冠",
        "keywords": ["花店"],
        **overrides,
    }


async def commit(plugin, entry):
    return await plugin.import_commit({"json": entry})


@pytest.mark.parametrize(
    ("modify", "reason"),
    [
        (lambda a: a["pages"].extend([a["pages"][-1]] * 9), "第 11 页"),
        (lambda a: a["pages"][1]["panels"].extend([panel()] * 10), "第 2 页"),
        (
            lambda a: a["pages"][1]["panels"][0].update(
                dialogue=[{"speaker": "self", "text": "花" * 31}]
            ),
            "第 2 页",
        ),
        (lambda a: a["pages"][1]["panels"][0].update(size="inset"), "第 2 页"),
        (lambda a: a["pages"][1]["panels"][0].update(size="square"), "第 2 页"),
        (lambda a: a["pages"][1].update(layout="花" * 101), "第 2 页"),
        (lambda a: a["pages"][1].update(panels=[]), "第 2 页"),
        (lambda a: a["pages"][1].update(continues="true"), "第 2 页"),
        (lambda a: a["pages"][1]["panels"][0].update(scene=" "), "第 2 页"),
        (lambda a: a["pages"][1]["panels"][0].update(characters=["unknown"]), "未知角色"),
        (lambda a: a["pages"][1]["panels"][0].update(characters=["self"]), "形象"),
        (lambda a: a["pages"][1]["panels"][0].update(characters=["sprout"]), "会话"),
    ],
)
async def test_invalid_later_page_never_renders(comic, modify, reason):
    plugin, _, renderer = comic
    await commit(plugin, character(kind="character", conversations=["private_test"]))
    args = arguments(panel(), panel())
    modify(args)
    result = await draw(plugin, args)
    message = result.message_for_model if isinstance(result, Denial) else result.content
    assert reason in message and "页" in message
    assert not renderer.requests


async def test_page_assets_prompt_previous_page_and_no_dialogue_in_result(comic):
    plugin, ctx, renderer = comic
    ctx.uploads["art"] = png("green")
    response = await commit(plugin, character(kind="character", upload_id="art"))
    assert response["status"] == 200
    assert "art" not in ctx.uploads
    args = arguments(panel(["sprout"]), panel(["sprout"]))
    args["style"] = "纸雕画风"
    result = await draw(plugin, args)
    assert result.status == "ok" and len(result.assets) == 2
    first, second = renderer.requests
    assert first["size"] == "1024x1536"
    assert "每页 1–10 格，通常 4–9 格" in first["prompt"]
    assert second["references"] == [result.assets[0].model_dump(mode="json"), *first["references"]]
    assert len(first["references"]) == 1
    assert all(word in first["prompt"] for word in ["纸雕画风", "蓝色花冠", "蓝花", "花开了", "叮"])
    assert (
        "第 2 页" in result.content and "嫩芽" in result.content and "花开了" not in result.content
    )
    assert result.assets[0].asset_id == hashlib.sha256(png("blue")).hexdigest()
    assert result.assets[1].asset_id == hashlib.sha256(png("red")).hexdigest()


async def test_no_partial_assets_after_failure(comic):
    plugin, ctx, renderer = comic
    renderer.fail_on = 2
    args = arguments(panel(), panel(), panel())
    args["pages"][2]["continues"] = True
    result = await draw(plugin, args)
    assert result.status == "error" and not result.assets
    assert "第 2 页" in result.content and len(renderer.requests) == 2
    assert await ctx.storage.keys() == []


async def test_invalid_second_render_omits_first_page(comic):
    plugin, ctx, renderer = comic

    async def render(method, args):
        response = await renderer.call(method, args)
        return response if len(renderer.requests) == 1 else {}

    ctx.services["image.render"] = SimpleNamespace(call=render)
    result = await draw(plugin, arguments(panel(), panel()))
    assert result.status == "error" and not result.assets and "第 2 页" in result.content


async def settle_until(condition):
    for _ in range(100):
        if condition():
            return
        await checkpoint()
    pytest.fail("render scheduler did not reach the expected state")


class ControlledRenderer:
    def __init__(self, ctx):
        self.ctx = ctx
        self.started = []
        self.pending = {}
        self.requests = {}
        self.assets = {}
        self.cancelled = set()
        self.peak = 0

    async def call(self, method, args):
        assert method == "render"
        n = int(re.search(r"漫画标题：蓝花（第 (\d+) 页）", args["prompt"])[1])
        assert n not in self.requests
        self.requests[n] = args
        self.pending[n] = asyncio.get_running_loop().create_future()
        self.peak = max(self.peak, len(self.pending))
        self.started.append(n)
        try:
            error = await self.pending[n]
            if error:
                return {"error": error}
            asset = await self.ctx.asset_writer.put(png((0, 0, n)), "image/png", "image-gen")
            self.assets[n] = asset
            return {"asset": asset.model_dump(mode="json")}
        except asyncio.CancelledError:
            self.cancelled.add(n)
            raise
        finally:
            del self.pending[n]

    async def expect_started(self, *pages):
        await settle_until(lambda: len(self.started) >= len(pages))
        assert sorted(self.started) == sorted(pages)
        self.started.clear()

    def finish(self, n, error=None):
        self.pending[n].set_result(error)


@asynccontextmanager
async def controlled_draw(comic, flags, cancel=None):
    plugin, ctx, _ = comic
    renderer = ControlledRenderer(ctx)
    ctx.services["image.render"] = renderer
    story = arguments(*(panel() for _ in flags))
    for n, (page, flag) in enumerate(zip(story["pages"], flags), 1):
        if flag is not None:
            page["continues"] = flag
        page["panels"].append(
            {
                "scene": f"亭子 {n}",
                "characters": [],
                "dialogue": [{"speaker": "旁白", "text": f"花瓣 {n}"}],
            }
        )
    task = asyncio.create_task(draw(plugin, story, cancel))
    try:
        yield renderer, task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_occlusion_only_on_pages_with_references(comic):
    plugin, _, renderer = comic
    assert (await draw(plugin, arguments(panel(), panel()))).status == "ok"
    first, second = renderer.requests
    assert not first["references"]
    # 0.5.0 的无图提示词，连空的参考图行也要保留。
    assert first["prompt"] == (
        "画出一整页漫画。\n"
        "竖版约 2:3。按本页实际格数分格，每页 1–10 格，通常 4–9 格，格子大小随情节变化，高潮可用全宽格或特写。"
        "日常小剧场，由铺垫发展到反转或吐槽。同场景保持背景一致，角色标志保持一致。"
        "画出指定分格、对话框和准确台词，短句一般不超过两行，每行约六至八字。拟声词画在画面里。"
        "不画真人长相，新闻中的真人由角色转述，必要时画不露脸的剪影。\n"
        "本页 1 格，从上到下、从左到右排列。按本页格数分格，格子大小随情节变化，不要排成整齐的网格。\n"
        "画风：Q 版二次元，浅色、干净线稿、平涂，搭配表情符号和效果线。\n"
        "漫画标题：蓝花（第 1 页）\n角色资料：{}\n所附参考图依次为：\n"
        '逐格分镜（含说话人及台词原文）：[{"characters": [], "scene": "虚构花园里开出一朵蓝花", '
        '"dialogue": [], "sfx": "叮"}]'
    )
    assert len(second["references"]) == 1
    assert_occlusion_after_references(second["prompt"])


def assert_occlusion_after_references(prompt):
    guidance = "参考图展示的是角色没有遮挡时的样子。在每一格里按服装、姿势和视角自然遮挡，遵循透视和物理：穿在外面的衣服会盖住身上的特征，被盖住的地方把衣服撑起，有开口才露出来。"
    lines = prompt.splitlines()
    assert lines.count(guidance) == 1
    assert lines[lines.index(guidance) - 1].startswith("所附参考图依次为：")


async def test_independent_pages_and_continuation_chain_return_in_page_order(comic):
    async with controlled_draw(comic, [True, None, True, True, False, None]) as (render, task):
        await render.expect_started(1)
        assert render.requests[1]["references"] == []
        render.finish(1)
        await render.expect_started(2, 5)
        render.finish(5)
        await render.expect_started(6)
        render.finish(2)
        await render.expect_started(3)
        render.finish(3)
        await render.expect_started(4)
        render.finish(4)
        render.finish(6)
        result = await task
    assert render.peak == 2 and result.status == "ok"
    assert list(result.assets) == [render.assets[n] for n in range(1, 7)]
    assert [f"第 {n} 页：无角色" for n in range(1, 7)] == result.content.splitlines()[1:]
    assert "只用于衔接" not in render.requests[1]["prompt"]
    for n, reference in [(2, 1), (3, 2), (4, 3), (5, 1), (6, 1)]:
        request = render.requests[n]
        assert request["references"] == [render.assets[reference].model_dump(mode="json")]
        label = "上一页（画风和衔接）" if n in (3, 4) else "第 1 页（画风）"
        assert f"所附参考图依次为：{label}\n" in request["prompt"]
        assert f"亭子 {n - 1}" in request["prompt"] and f"花瓣 {n - 1}" in request["prompt"]
        assert "只用于衔接，不画进本页" in request["prompt"]


async def test_single_slot_preserves_order_and_style_reference(comic):
    comic[1].config = {"max_parallel_pages": 1}
    async with controlled_draw(comic, [None, None, True, None]) as (render, task):
        for n in range(1, 5):
            await render.expect_started(n)
            render.finish(n)
        assert (await task).status == "ok"
    assert render.peak == 1
    assert [render.requests[n]["references"][0]["asset_id"] for n in (2, 3, 4)] == [
        render.assets[n].asset_id for n in (1, 2, 1)
    ]


async def test_four_slots_respect_configured_limit(comic):
    comic[1].config = {"max_parallel_pages": 4}
    async with controlled_draw(comic, [None] * 6) as (render, task):
        await render.expect_started(1)
        render.finish(1)
        await render.expect_started(2, 3, 4, 5)
        render.finish(5)
        await render.expect_started(6)
        for n in (6, 4, 3, 2):
            render.finish(n)
        assert (await task).status == "ok"
    assert render.peak == 4


@pytest.mark.parametrize("stop", ["rate_limited", "token", "task"])
async def test_failure_or_cancellation_drains_siblings_and_stops_queued_pages(comic, stop):
    cancel = CancelToken()
    async with controlled_draw(comic, [None] * 4, cancel) as (render, task):
        await render.expect_started(1)
        render.finish(1)
        await render.expect_started(2, 3)
        if stop == "rate_limited":
            render.finish(2, "rate_limited")
            await settle_until(task.done)
            result = task.result()
            assert result.status == "error" and result.error.code == "rate_limited"
            assert "第 2 页" in result.content and not result.assets
            assert render.cancelled == {3}
        else:
            if stop == "token":
                cancel.cancel()
            else:
                task.cancel()
            await settle_until(task.done)
            assert task.cancelled()
            assert render.cancelled == {2, 3}
    assert set(render.requests) == {1, 2, 3} and not render.pending
    assert await works(comic[0], "comics") == []


async def test_reference_previews_revalidate_and_strip_metadata(comic):
    plugin, ctx, _ = comic
    ctx.uploads["art"] = png(size=(2100, 210))
    entry = character(kind="character", upload_id="art")

    async def preview():
        return await plugin.import_preview({"query": {"entry": json.dumps(entry)}})

    response = await preview()
    assert response["status"] == 200
    assert (
        "画图服务商" in response["json"]["description"]
        and "2100" in response["json"]["description"]
    )
    assert await ctx.storage.keys() == []
    ctx.uploads["art"] = b"not an image"
    assert (await commit(plugin, entry))["status"] == 400
    assert await ctx.storage.keys() == []
    ctx.uploads["art"] = png(size=(2100, 210))
    assert (await commit(plugin, entry))["status"] == 200
    role = await ctx.storage.get("character.sprout")
    data = await ctx.assets.read(role["references"][0]["asset_id"])
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (2048, 205) and not image.info


async def test_context_roster_visibility_and_budget(comic):
    plugin, _, _ = comic
    await commit(plugin, character(kind="character"))
    await commit(
        plugin,
        character(
            kind="character", character_id="secret", name="隐藏角色", conversations=["other"]
        ),
    )
    req = SimpleNamespace(conversation=sample_conversation(), has_appearance=True, budget_chars=300)
    section = await plugin.contribute(req)
    assert all(word in section.text for word in ["self", "嫩芽", "sprout", "花店"])
    assert "隐藏" not in section.text
    await commit(plugin, character(kind="character", keywords=["花" * 310]))
    section = await plugin.contribute(req)
    assert len(section.text) <= 300 and "嫩芽" in section.text
    assert "花" not in section.text and "sprout" not in section.text


async def test_recent_comics_store_only_five_summaries_per_conversation(comic):
    plugin, ctx, _ = comic
    group = sample_conversation()
    private = group.model_copy(
        update={"conversation_id": "owner_private", "kind": "private", "scene": "owner_private"}
    )
    scene = "纸偶沿着彩绸翻过三座纸山来到风车脚下准备跳舞"
    story = arguments(panel(), panel())
    story["pages"][0]["panels"] = [
        {**panel(), "scene": scene, "dialogue": [{"speaker": "旁白", "text": "虚构的秘密台词"}]}
    ] * 4
    story["pages"][1]["panels"] = [panel()] * 7
    story["title"] = "私聊的纸风车"
    assert (await draw(plugin, story, conversation=private)).status == "ok"
    for n in range(6):
        story["title"] = f"纸偶第{n}幕"
        assert (await draw(plugin, story, conversation=group)).status == "ok"
        ctx.clock.advance(24 * 60 * 60)

    # Recreate the plugin to exercise persistent storage rather than an in-memory list.
    plugin = type(plugin)()
    await plugin.start(ctx)
    req = SimpleNamespace(conversation=group, has_appearance=False, budget_chars=600)
    section = await plugin.contribute(req)
    assert "最近画过的" in section.text
    assert "纸偶第0幕" not in section.text and "私聊的纸风车" not in section.text
    for n in range(1, 6):
        assert f"纸偶第{n}幕" in section.text and f"2000-01-0{n + 1}" in section.text
    assert scene[:20] in section.text and scene[:21] not in section.text
    assert "4、7 格" in section.text
    req.conversation = private
    private_text = (await plugin.contribute(req)).text
    assert "私聊的纸风车" in private_text and "纸偶第" not in private_text
    req.conversation = None
    assert "最近画过的" not in (await plugin.contribute(req)).text

    records = [await ctx.storage.get(k) for k in await ctx.storage.keys("recent.")]
    assert sorted(map(len, records)) == [1, 5]
    for rows in records:
        for row in rows:
            assert set(row) == {"date", "title", "scene", "panels"}
            assert row["scene"] == scene[:20] and row["panels"] == [4, 7]


async def test_recent_comics_share_context_budget_with_roster(comic):
    plugin, _, _ = comic
    await commit(plugin, character(kind="character", keywords=["蘑" * 260]))
    for n in range(5):
        story = arguments(panel())
        story["title"] = f"虚构舞台{n}" + "戏" * 64
        await draw(plugin, story)
    req = SimpleNamespace(conversation=sample_conversation(), has_appearance=True, budget_chars=900)
    text = (await plugin.contribute(req)).text
    assert 600 < len(text) <= 900
    assert "嫩芽" in text and text.index("嫩芽") < text.index("最近画过的")
    assert all(f"虚构舞台{n}" in text for n in range(5))
    req.budget_chars = 50
    assert len((await plugin.contribute(req)).text) <= 50


async def test_concurrent_draws_keep_both_recent_comics(comic):
    plugin, _, _ = comic
    a, b = arguments(panel()), arguments(panel())
    a["title"], b["title"] = "纸偶的厨房", "纸偶的水车"
    results = await asyncio.gather(draw(plugin, a), draw(plugin, b))
    assert all(result.status == "ok" for result in results)
    req = SimpleNamespace(conversation=sample_conversation(), has_appearance=True, budget_chars=600)
    text = (await plugin.contribute(req)).text
    assert a["title"] in text and b["title"] in text


async def test_font_rejects_missing_chinese_and_invalid_files(comic):
    plugin, ctx, _ = comic
    for data in (ImageFont.load_default().font_bytes, b"not a font", b"x" * (30 * 1024 * 1024 + 1)):
        ctx.uploads["font"] = data
        entry = {"kind": "font", "purpose": "title", "upload_id": "font"}
        response = await plugin.import_preview({"query": {"entry": json.dumps(entry)}})
        assert response["status"] == 400
        assert (await commit(plugin, entry))["status"] == 400
    assert await ctx.storage.keys() == []


def test_manifest_tool_constraints_and_confirmation():
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    tool = manifest["contributes"]["tools"][0]
    assert tool["name"] == "draw_comic" and tool["heavy"]
    assert "oneOf" not in tool["parameters"]["properties"]["series"]
    assert all(
        word in tool["description"]
        for word in ("短", "真人", "角色表", "self", "来源", "continues", "换场景")
    )
    assert all(
        rule in tool["description"]
        for rule in ("指定", "1–4 页", "4–9 格", "不同的题材和场景", "场景、动作和表情")
    )
    assert any(example["call"] and "两页" in example["input"] for example in tool["examples"])
    assert all(word in tool["description"] for word in ("1–10 格", "size", "layout", "独立短篇"))
    assert any("整页一格" in ex["input"] for ex in tool["examples"] if ex["call"])
    assert tool["timeout_s"] == 3600
    page = tool["parameters"]["properties"]["pages"]["items"]
    assert (
        page["properties"]["continues"]["type"] == "boolean" and "continues" not in page["required"]
    )
    parallel = manifest["config"]["properties"]["max_parallel_pages"].copy()
    assert parallel.pop("x-ui")["unit"] == "页"
    assert parallel == {
        "type": "integer",
        "minimum": 1,
        "maximum": 4,
        "default": 2,
    }
    section = manifest["contributes"]["context_section"]
    assert section["budget_chars"] == 2200 and section["when_tool"] == "draw_comic"
    commit_route = next(r for r in manifest["contributes"]["api_routes"] if r["method"] == "POST")
    assert commit_route["confirm"] and commit_route["admin_password"]


async def test_offscreen_narration_and_long_character_ids(comic):
    plugin, _, renderer = comic
    role_id = "a" * 202
    response = await commit(plugin, character(kind="character", character_id=role_id))
    assert response["status"] == 200
    scene = panel([role_id])
    scene["dialogue"] = [{"speaker": "旁白", "text": "蓝花开了"}]
    result = await draw(plugin, arguments(scene))
    assert result.status == "ok" and "蓝色花冠" in renderer.requests[0]["prompt"]


@pytest.mark.parametrize("role", ["self", "NotValid", "../bad"])
async def test_reserved_and_invalid_ids_refused(comic, role):
    plugin, _, _ = comic
    assert (await commit(plugin, character(kind="character", character_id=role)))["status"] == 400


async def test_self_uses_current_order_and_result_names_missing_picture(comic):
    plugin, ctx, renderer = comic
    refs = [
        await ctx.asset_writer.put(png(color), "image/png", "fictional")
        for color in ("red", "blue")
    ]

    async def current():
        return SimpleNamespace(description="月牙形花冠", references=refs)

    ctx.appearance = SimpleNamespace(current=current)
    await commit(plugin, character(kind="character"))
    result = await draw(plugin, arguments(panel(["sprout", "self"])))
    assert result.status == "ok"
    assert renderer.requests[0]["references"] == [ref.model_dump(mode="json") for ref in refs]
    assert "月牙形花冠" in renderer.requests[0]["prompt"]
    assert_occlusion_after_references(renderer.requests[0]["prompt"])
    assert "未附参考图：sprout" in result.content


async def test_duplicate_reference_six_limit_and_protected_metadata(comic):
    plugin, ctx, _ = comic
    first = character(kind="character", conversations=["test_group"], upload_id="first")
    ctx.uploads["first"] = png("red")
    assert (await commit(plugin, first))["status"] == 200
    minimal = {"kind": "character", "character_id": "sprout", "upload_id": "more"}
    ctx.uploads["more"] = png("red")
    assert (await commit(plugin, minimal))["status"] == 400
    for index in range(5):
        ctx.uploads["more"] = png((30, 40, index))
        assert (await commit(plugin, minimal))["status"] == 200
    ctx.uploads["more"] = png("green")
    assert (await commit(plugin, minimal))["status"] == 400
    record = await ctx.storage.get("character.sprout")
    assert len(record["references"]) == 6 and record["conversations"] == ["test_group"]


def test_oversize_pixels_bytes_and_truncated_images(comic_media):
    import struct
    import zlib

    # Change only the IHDR size and CRC to exercise the pixel gate before decode.
    data = bytearray(png())
    data[16:24] = struct.pack(">II", 10_000, 5_001)
    data[29:33] = struct.pack(">I", zlib.crc32(data[12:29]))
    for invalid in (bytes(data), png()[:40], b"x" * (20 * 1024 * 1024 + 1)):
        with pytest.raises(ValueError):
            comic_media.reference_image(invalid)


@pytest.fixture
def comic_media():
    spec = importlib.util.spec_from_file_location("fictional_media", ROOT / "media.py")
    media = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(media)
    return media


def fictional_font():
    """Map test Chinese characters to a visible glyph of Pillow's in-memory fixture font."""
    import string
    import struct

    data = bytearray(ImageFont.load_default().font_bytes)
    count = int.from_bytes(data[4:6], "big")
    for offset in range(12, 12 + 16 * count, 16):
        if data[offset : offset + 4] == b"cmap":
            break
    else:
        raise AssertionError("fixture font lacks a cmap")
    codes = sorted({ord(c) for c in "中国年月日第页漫画标题说明蓝花例-" + string.digits})
    groups = b"".join(struct.pack(">III", code, code, 4) for code in codes)
    subtable = struct.pack(">HHIII", 12, 0, 16 + len(groups), 0, len(codes)) + groups
    cmap = struct.pack(">HHHHI", 0, 1, 3, 10, 12) + subtable
    data.extend(b"\0" * (-len(data) % 4))
    checksum = (
        sum(int.from_bytes(cmap[i : i + 4], "big") for i in range(0, len(cmap), 4)) & 0xFFFFFFFF
    )
    data[offset + 4 : offset + 16] = struct.pack(">III", checksum, len(data), len(cmap))
    data.extend(cmap)
    return bytes(data)


async def test_font_import_license_private_storage_and_header_footer(comic):
    plugin, ctx, _ = comic
    font = fictional_font()
    for purpose in ["title", "caption"]:
        ctx.uploads["font"] = font
        entry = {"kind": "font", "upload_id": "font", "purpose": purpose}
        preview = await plugin.import_preview({"query": {"entry": json.dumps(entry)}})
        assert preview["status"] == 200
        assert all(s in preview["json"]["description"] for s in (purpose, "许可证", "简体中文"))
        assert (await commit(plugin, entry))["status"] == 200
        saved = await ctx.storage.get("font." + purpose)
        assert saved["license_confirmed_at"] == ctx.clock.now().isoformat()
        assert (ctx.storage.path / "fonts" / saved["filename"]).read_bytes() == font
        assert "font" not in ctx.uploads
    result = await draw(plugin, arguments(panel()))
    data = await ctx.assets.read(result.assets[0].asset_id)
    assert data != png("blue")
    assert (await works(plugin, "comics"))[0]["images"] == [result.assets[0].asset_id]
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (1024, 1536)
        for region in [(0, 0, 1024, 78), (0, 1458, 1024, 1536)]:
            assert image.crop(region).convert("L").getextrema() == (0, 255)
    ctx.config = {"header_footer": False}
    result = await draw(plugin, arguments(panel()))
    assert await ctx.assets.read(result.assets[0].asset_id) == png("red")


async def test_cli_shows_preview_then_commits_upload_id(comic, capsys):
    from clytie.sdk.types import ApiResponse

    plugin, _, _ = comic
    seen = []

    class Api:
        async def request(self, method, path, **kwargs):
            seen.append((method, path, kwargs))
            if method == "POST":
                assert "字体许可证" in capsys.readouterr().out
            return ApiResponse(
                status=200, json={"ok": True, "result": {"description": "字体许可证"}}
            )

    result = await plugin.font_import(
        {"companion_id": "companion_a", "upload_id": "demo", "purpose": "title"}, Api()
    )
    assert result == 0
    assert [row[0] for row in seen] == ["GET", "POST"]
    assert seen[1][2]["json"] == json.loads(seen[0][2]["query"]["entry"])


async def test_layout_directions_are_page_specific(comic):
    plugin, _, renderer = comic
    story = arguments(panel(), panel())
    story["pages"][1].update(
        layout="末格出血", panels=[dict(panel(), size="wide"), panel(), dict(panel(), size="inset")]
    )
    assert (await draw(plugin, story)).status == "ok"
    opening, ending = (req["prompt"] for req in renderer.requests)
    assert "本页 1 格" in opening and "不要排成整齐的网格" in opening
    assert "末格出血" not in opening
    assert all(
        s in ending for s in ("本页 3 格", "全宽横格", "由画面安排", "压在第 2 格", "末格出血")
    )


def episode(**series):
    story = arguments(panel())
    story["series"] = {"synopsis": "纸船找到了港口", **series}
    return story


NEW = {"title": "纸船游记", "premise": "纸船寻找纸做的港口"}


async def works(plugin, panel_id):
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))["contributes"]
    panels = manifest.get("webui_panels", [])
    assert [(p["id"], p["title"], p["kind"], p["placement"]) for p in panels] == [
        ("comics", "漫画", "gallery", "works"),
        ("series", "连载", "cards", "works"),
        ("cast", "角色表", "cards", "works"),
    ]
    path = next(p["data_route"] for p in panels if p["id"] == panel_id)
    route = next(r for r in manifest["api_routes"] if r["method"] == "GET" and r["path"] == path)
    response = await getattr(plugin, route["handler"])({})
    assert response["status"] == 200
    return response["json"]["items"]


async def test_cast_panel_only_exposes_primary_reference_and_scope_count(comic):
    plugin, ctx, _ = comic
    for color in ("red", "green"):
        ctx.uploads["art"] = png(color)
        entry = character(
            kind="character",
            upload_id="art",
            conversations=["test_group"],
            personality="花" * 81,
            relation="友" * 81,
        )
        assert (await commit(plugin, entry))["status"] == 200
    await commit(plugin, character(kind="character", character_id="bud", name="花苞"))
    refs = (await ctx.storage.get("character.sprout"))["references"]
    cards = {card["id"]: card for card in await works(plugin, "cast")}
    assert cards["sprout"] == {
        "id": "sprout",
        "title": "嫩芽",
        "subtitle": "限定 1 个会话 · 2 张参考图",
        "image": refs[0]["asset_id"],
        "text": "性格　" + "花" * 80 + "\n关系　" + "友" * 80,
        "chips": ["花店"],
    }
    assert "image" not in cards["bud"] and "所有会话" in cards["bud"]["subtitle"]
    assert refs[1]["asset_id"] not in str(cards) and "test_group" not in str(cards)


async def test_series_panel_includes_finished_latest_synopsis_without_private_origin(comic):
    plugin, _, _ = comic
    await draw(plugin, episode(new=NEW))
    await draw(plugin, episode(id="s1", synopsis="纸船启程回家", finale=True))
    await draw(plugin, episode(new=NEW))
    await plugin.set_series({"json": {"id": "s2", "status": "paused"}})
    first, second = await works(plugin, "series")
    assert first == {
        "id": "s1",
        "title": "纸船游记",
        "subtitle": "s1 · 2000-01-01 · 群",
        "text": "上一话：纸船启程回家",
        "chips": ["完结"],
        "progress": {"done": 2},
    }
    assert second["chips"] == ["暂停"] and second["progress"] == {"done": 1}
    assert "test_group" not in str(second) and "last_page" not in str(second)
    assert "纸船启程回家" not in str(await plugin.list_series({}))


async def test_gallery_panel_uses_registered_finished_pages_in_order(comic, monkeypatch):
    plugin, ctx, renderer = comic
    alias = "c" * 64
    original_read = ctx.assets.read
    original = await ctx.asset_writer.put(png("blue"), "image/png", "image-gen")

    async def read(asset_id):
        return await original_read(original.asset_id if asset_id == alias else asset_id)

    async def render(method, args):
        result = await renderer.call(method, args)
        if len(renderer.requests) == 1:
            result["asset"]["asset_id"] = alias
        ctx.clock.advance(60)
        return result

    monkeypatch.setattr(ctx.assets, "read", read)
    ctx.services["image.render"] = SimpleNamespace(call=render)
    story = episode(new=NEW)
    story["pages"].append({"panels": [panel()]})
    feed = sample_conversation().model_copy(update={"conversation_id": "feed:test_account"})
    result = await draw(plugin, story, conversation=feed)
    assert result.status == "ok"
    [item] = await works(plugin, "comics")
    assert item["images"] == [original.asset_id, result.assets[1].asset_id]
    assert item["title"] == "蓝花" and item["at"] == ctx.clock.now().isoformat()
    assert item["meta"] == ["2 页", "用时 2 分钟"]
    assert item["badges"] == ["动态", "连载 s1《纸船游记》"]
    assert alias not in str(item) and "test_account" not in str(item)
    [record] = await ctx.storage.get("works")
    assert record == {
        "title": "蓝花",
        "at": item["at"],
        "pages": 2,
        "seconds": 120,
        "scene": "动态",
        "series": {"id": "s1", "title": "纸船游记"},
        "images": item["images"],
    }
    monkeypatch.setattr(ctx.assets, "read", original_read)
    assert await ctx.assets.read(item["images"][0]) == png("blue")
    ctx.assets._items.pop(original.asset_id)
    assert await works(plugin, "comics") == [item]


async def test_gallery_panel_never_backfills_legacy_summaries_or_series_last_pages(comic):
    plugin, ctx, _ = comic
    old = [{"date": "2000-01-01", "title": "旧作", "scene": "旧日花园", "panels": [2]}]
    await ctx.storage.set("recent.fake", old)
    page = await ctx.asset_writer.put(png(), "image/png", "image-gen")
    row = {
        "id": "s1",
        "title": "纸船游记",
        "status": "active",
        "origin": {"kind": "群"},
        "episodes": [
            {"date": "2000-01-01", "synopsis": "旧港口", "last_page": page.model_dump(mode="json")}
        ],
    }
    await ctx.storage.set("series.s1", row)
    restarted = type(plugin)()
    await restarted.start(ctx)
    assert await works(restarted, "comics") == []
    assert (await works(restarted, "series"))[0]["text"] == "上一话：旧港口"
    assert await ctx.storage.get("recent.fake") == old
    assert await ctx.storage.get("series.s1") == row


async def test_gallery_panel_keeps_twenty_completed_comics_across_restart(comic):
    plugin, ctx, renderer = comic
    assert await works(plugin, "comics") == []
    for index in range(21):
        story = {**arguments(panel()), "title": f"花园第{index}幕"}
        assert (await draw(plugin, story)).status == "ok"
    renderer.fail_on = 22
    assert (await draw(plugin, arguments(panel()))).status == "error"
    restarted = type(plugin)()
    await restarted.start(ctx)
    items = await works(restarted, "comics")
    assert [item["title"] for item in items] == [f"花园第{i}幕" for i in range(20, 0, -1)]
    assert len({item["id"] for item in items}) == 20
    assert all(item["badges"] == ["群", "短篇"] for item in items)
    assert "test_group" not in str(items)


async def test_gallery_keeps_stable_ids_for_other_works_and_limits_public_fields(comic):
    plugin, ctx, _ = comic
    private = sample_conversation().model_copy(
        update={"conversation_id": "test_private", "kind": "private", "scene": "owner_private"}
    )
    await draw(plugin, {**arguments(panel()), "title": "云" * 201}, conversation=private)
    [first] = await works(plugin, "comics")
    assert first["badges"] == ["主人私聊", "短篇"] and len(first["title"]) == 200
    ctx.clock.advance(1)
    await draw(plugin, arguments(panel()))
    assert (await works(plugin, "comics"))[-1] == first
    assert "test_private" not in str(await ctx.storage.get("works"))


def test_stage_config_schema():
    config = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))["config"]
    validator = Draft202012Validator(config)
    assert validator.is_valid({})
    assert validator.is_valid({"stage": ""})
    assert validator.is_valid({"stage": "🌱" * 400})
    [error] = validator.iter_errors({"stage": "🌱" * 401})
    assert list(error.path) == ["stage"] and error.validator == "maxLength"
    assert not validator.is_valid({"stage": 42})
    assert config["properties"]["stage"]["default"] == ""


@pytest.mark.parametrize("config", [{}, {"stage": ""}])
async def test_empty_stage_preserves_c3_text_and_budget(comic, config):
    plugin, ctx, _ = comic
    ctx.config = config
    role = character(personality="喜欢押韵", relation="同船伙伴")
    await ctx.storage.set("character.sprout", role)
    assert (await draw(plugin, episode(new=NEW))).status == "ok"
    req = SimpleNamespace(
        conversation=sample_conversation(), has_appearance=True, budget_chars=6000
    )
    roster = "self 可用。\n嫩芽（sprout）花店；喜欢押韵；同船伙伴"
    recent = "\n最近画过的：\n2000-01-01 · 1 格 · 虚构花园里开出一朵蓝花 · 蓝花"
    series = "\n连载中：\ns1《纸船游记》1 话"
    assert (await plugin.contribute(req)).text == roster + recent + series + "：纸船找到了港口"
    # A roster between 1200 and 1600 characters already used names only in C3.
    await ctx.storage.set("character.sprout", {**role, "keywords": ["花" * 1200]})
    assert (await plugin.contribute(req)).text == "self 可用。\n嫩芽" + recent + series


async def test_stage_budget_compression_order(comic):
    plugin, ctx, _ = comic
    stage = "纸" * 150 + "船" * 200
    ctx.config = {"stage": stage}
    note = (
        "小剧场默认在这个舞台上演；独立短篇和每日一报也可以换别的场景。"
        "舞台只是漫画里的设定，聊天时不把它当成自己真实的经历。"
    )
    for n in range(12):
        role = character(character_id=f"sprout-{n}", keywords=["花" * 120])
        await ctx.storage.set("character." + role["character_id"], role)
    role.update(personality="喜欢押韵", relation="同船伙伴")
    await ctx.storage.set("character." + role["character_id"], role)
    assert (await draw(plugin, episode(new=NEW))).status == "ok"
    req = SimpleNamespace(
        conversation=sample_conversation(), has_appearance=True, budget_chars=6000
    )
    full = (await plugin.contribute(req)).text
    prefix = f"舞台：{stage}\n{note}\n"
    assert full.startswith(prefix + "self 可用。")
    assert 1600 < len(full) <= 2200 and "纸船找到了港口" in full
    # Exceed the plugin budget even when the host offers more.
    await ctx.storage.set(
        "character.sprout-11", {**role, "keywords": ["花" * (120 + 2201 - len(full))]}
    )
    capped = (await plugin.contribute(req)).text
    assert len(capped) <= 2200 and "纸船找到了港口" not in capped
    await ctx.storage.set("character.sprout-11", role)
    expected = full
    for before, after in [
        ("：纸船找到了港口", ""),
        ("；喜欢押韵；同船伙伴", ""),
        (stage, stage[:150]),
    ]:
        req.budget_chars = len(expected) - 1
        assert before in expected
        expected = expected.replace(before, after)
        assert (await plugin.contribute(req)).text == expected
    req.budget_chars = len(expected) - 1
    names_only = (await plugin.contribute(req)).text
    assert names_only == re.sub(r"（sprout-\d+）花+", "", expected)
    req.budget_chars = len(names_only)
    assert (await plugin.contribute(req)).text == names_only
    req.budget_chars -= 1
    fallback = (await plugin.contribute(req)).text
    ctx.config = {"stage": ""}
    assert fallback == (await plugin.contribute(req)).text


@pytest.mark.parametrize("budget", [1, 65, 200])
async def test_stage_and_note_fall_back_together_to_c3(comic, budget):
    plugin, ctx, _ = comic
    await ctx.storage.set(
        "character.sprout", character(personality="喜欢押韵", relation="同船伙伴")
    )
    assert (await draw(plugin, episode(new=NEW))).status == "ok"
    req = SimpleNamespace(
        conversation=sample_conversation(), has_appearance=True, budget_chars=budget
    )
    original = (await plugin.contribute(req)).text
    ctx.config = {"stage": "灯" * 400}
    actual = (await plugin.contribute(req)).text
    assert actual == original
    assert "舞台" not in actual and "灯" not in actual and "小剧场" not in actual


async def test_serial_continuity_success_failure_and_ownership(comic):
    plugin, ctx, renderer = comic
    story = episode(new=NEW)
    story["pages"].append({"panels": [panel()]})
    opened = await draw(plugin, story)
    assert opened.status == "ok"
    group = sample_conversation()
    other = group.model_copy(update={"conversation_id": "another_group"})
    for args, conv in [(episode(id="s1"), other), (episode(id="s9"), group)]:
        denied = await draw(plugin, args, conversation=conv)
        assert denied.status != "ok" and len(renderer.requests) == 2
    renderer.fail_on = 3
    assert (await draw(plugin, episode(id="s1"))).status == "error"
    assert renderer.requests[-1]["references"] == [opened.assets[-1].model_dump(mode="json")]
    assert "纸船找到了港口" in renderer.requests[-1]["prompt"]
    assert "只用于衔接剧情，不画进本页" in renderer.requests[-1]["prompt"]
    ctx.assets._items.pop(opened.assets[-1].asset_id)
    assert (await draw(plugin, episode(id="s1", finale=True))).status == "ok"
    assert renderer.requests[-1]["references"] == []
    assert (await draw(plugin, episode(id="s1"))).status != "ok"
    assert len(renderer.requests) == 4
    records = await ctx.storage.get("series.s1")
    assert records["status"] == "finished"
    assert [row["number"] for row in records["episodes"]] == [1, 2]
    assert all(k not in json.dumps(records) for k in ("scene", "panels", "dialogue"))


async def test_series_management_and_active_limit(comic, capsys):
    plugin, ctx, renderer = comic
    ctx.config = {"max_active_series": 1}

    class Api:
        async def request(self, method, path, **kwargs):
            assert path.endswith(
                "/plugins/comic-maker/series"
                if method == "GET"
                else "/plugins/comic-maker/series/status"
            )
            response = await (
                plugin.list_series({}) if method == "GET" else plugin.set_series(kwargs)
            )
            return SimpleNamespace(
                json={"ok": response["status"] == 200, "result": response["json"]}
            )

    api = Api()
    base = {"companion_id": "companion_a"}

    async def change(id, status):
        return await plugin.series_set({**base, "id": id, "status": status}, api)

    results = await asyncio.gather(draw(plugin, episode(new=NEW)), draw(plugin, episode(new=NEW)))
    assert sum(result.status == "ok" for result in results) == 1
    assert await change("s1", "paused") == 0
    assert (await draw(plugin, episode(new=NEW))).status == "ok"
    assert await change("s1", "active") != 0
    assert (await draw(plugin, episode(id="s1"))).status != "ok"
    assert len(renderer.requests) == 2
    assert await change("s2", "finished") == 0
    assert (await draw(plugin, episode(id="s1"))).status == "ok"
    assert await plugin.series_list(base, api) == 0
    listing = capsys.readouterr().out
    assert all(s in listing for s in ("s1", "纸船游记", "active", "群", "2000-01-01"))
    assert "纸船找到了港口" not in listing


async def test_serial_context_and_character_details(comic):
    plugin, ctx, renderer = comic
    ctx.uploads["art"] = png()
    entry = character(kind="character", upload_id="art", personality="喜欢押韵", relation="老搭档")
    assert (await commit(plugin, entry))["status"] == 200
    update = {"kind": "character", "character_id": "sprout", "relation": "同船伙伴"}
    assert (await commit(plugin, update))["status"] == 200
    for key, count in [("personality", 201), ("relation", 101)]:
        assert (await commit(plugin, {**update, key: "花" * count}))["status"] == 400
    group = sample_conversation()
    story = episode(new=NEW)
    story["pages"] = arguments(panel(["sprout"]))["pages"]
    await draw(plugin, story)
    assert all(s not in renderer.requests[0]["prompt"] for s in ("喜欢押韵", "同船伙伴"))
    req = SimpleNamespace(conversation=group, has_appearance=False, budget_chars=1200, actor=None)
    full = (await plugin.contribute(req)).text
    assert full.index("同船伙伴") < full.index("最近画过的") < full.index("连载中")
    assert all(s in full for s in ("喜欢押韵", "纸船找到了港口", "s1", "纸船游记"))
    req.budget_chars = len(full) - 1
    trimmed = (await plugin.contribute(req)).text
    assert "纸船找到了港口" not in trimmed and "同船伙伴" in trimmed
    req.budget_chars = len(trimmed) - 1
    trimmed = (await plugin.contribute(req)).text
    assert "同船伙伴" not in trimmed and "花店" in trimmed
    req.budget_chars = 1200
    req.conversation = group.model_copy(update={"conversation_id": "other_group"})
    assert "纸船游记" not in (await plugin.contribute(req)).text
    req.conversation = group.model_copy(
        update={"kind": "private", "conversation_id": "owner_dm", "scene": "owner_private"}
    )
    req.actor = SimpleNamespace(role="owner")
    other = (await plugin.contribute(req)).text
    assert "纸船游记" in other and "群" in other and "1 话" in other
    assert all(s not in other for s in ("s1", "纸船找到了港口", group.conversation_id))


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"id": "s1", "new": NEW},
        {"new": {**NEW, "title": "船" * 31}},
        {"new": {**NEW, "premise": "船" * 301}},
        {"new": NEW, "synopsis": "船" * 201},
        {"new": NEW, "finale": "yes"},
    ],
)
async def test_invalid_series_options_never_render(comic, options):
    plugin, ctx, renderer = comic
    result = await draw(plugin, episode(**options))
    assert isinstance(result, Denial)
    assert not renderer.requests and not await ctx.storage.keys()


async def test_feed_series_is_scoped_to_account_and_owner(comic):
    plugin, _, renderer = comic
    group = sample_conversation()
    feed = group.model_copy(update={"channel_id": "fake", "conversation_id": "feed:fake"})
    opened = await draw(plugin, episode(new=NEW), conversation=feed)
    assert opened.status == "ok"

    def request(conv, role=None):
        return SimpleNamespace(
            conversation=conv,
            actor=SimpleNamespace(role=role) if role else None,
            has_appearance=False,
            budget_chars=1200,
        )

    assert "纸船找到了港口" in (await plugin.contribute(request(feed))).text
    other = feed.model_copy(update={"channel_id": "other", "conversation_id": "feed:other"})
    assert "纸船游记" not in (await plugin.contribute(request(other))).text
    private = group.model_copy(update={"kind": "private", "conversation_id": "private_chat"})
    assert "纸船游记" not in (await plugin.contribute(request(private, "peer"))).text
    text = (await plugin.contribute(request(private, "owner"))).text
    assert "动态" in text and "纸船游记" in text
    assert all(s not in text for s in ("s1", "feed:fake", "纸船找到了港口"))
    assert (await draw(plugin, episode(id="s1"), conversation=private)).status != "ok"
    assert len(renderer.requests) == 1


async def test_failed_first_episode_leaves_no_series(comic):
    plugin, ctx, renderer = comic
    renderer.fail_on = 1
    assert (await draw(plugin, episode(new=NEW))).status == "error"
    assert not await ctx.storage.keys()
    await draw(plugin, episode(new=NEW))
    assert await ctx.storage.keys("series.") == ["series.s1"]


@asynccontextmanager
async def blocked_render(comic):
    plugin, ctx, renderer = comic
    started = []
    release = asyncio.Event()
    tasks = []

    async def render(method, args):
        started.append(args)
        await release.wait()
        return await renderer.call(method, args)

    def start(args, conversation=None):
        task = asyncio.create_task(draw(plugin, args, conversation=conversation))
        tasks.append(task)
        return task

    ctx.services["image.render"] = SimpleNamespace(call=render)
    try:
        yield started, release, start
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        ctx.services["image.render"] = renderer


async def test_new_series_reservations_share_capacity_across_conversations(comic):
    plugin, ctx, _ = comic
    ctx.config = {"max_active_series": 2}
    first = sample_conversation()
    second = first.model_copy(update={"conversation_id": "other_group"})
    async with blocked_render(comic) as (started, release, start):
        a = start(episode(new=NEW), first)
        b = start(episode(new=NEW), second)
        await settle_until(lambda: len(started) == 2)
        rejected = start(episode(new=NEW), first)
        await settle_until(rejected.done)
        assert "连载中已满" in rejected.result().content
        assert await ctx.storage.keys("series.") == []
        release.set()
        assert all(r.status == "ok" for r in await asyncio.gather(a, b))
    records = [await ctx.storage.get(k) for k in await ctx.storage.keys("series.")]
    assert {r["id"] for r in records} == {"s1", "s2"}
    assert {r["origin"]["conversation_id"] for r in records} == {
        first.conversation_id,
        second.conversation_id,
    }


async def test_resumed_series_reserves_capacity_and_set_returns_while_drawing(comic):
    plugin, ctx, _ = comic
    ctx.config = {"max_active_series": 1}

    async def change(series_id, status):
        return await plugin.set_series({"json": {"id": series_id, "status": status}})

    for series_id in ("s1", "s2"):
        assert (await draw(plugin, episode(new=NEW))).status == "ok"
        assert (await change(series_id, "paused"))["status"] == 200
    async with blocked_render(comic) as (started, release, start):
        drawing = start(episode(id="s1"))
        await settle_until(lambda: bool(started))
        duplicate = start(episode(id="s1"))
        await settle_until(duplicate.done)
        assert "这部连载正在画" in duplicate.result().content
        waiting = asyncio.create_task(change("s2", "active"))
        try:
            await settle_until(waiting.done)
            assert waiting.result()["status"] == 400
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        assert (await change("s1", "active"))["status"] == 200
        assert (await change("s1", "finished"))["status"] == 200
        assert (await change("s2", "active"))["status"] == 400
        release.set()
        assert (await drawing).status == "ok"
    saved = await ctx.storage.get("series.s1")
    assert saved["status"] == "finished" and len(saved["episodes"]) == 2
    assert (await change("s2", "active"))["status"] == 200


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
async def test_interrupted_series_releases_id_and_capacity(comic, outcome):
    plugin, ctx, renderer = comic
    ctx.config = {"max_active_series": 1}
    async with blocked_render(comic) as (started, release, start):
        drawing = start(episode(new=NEW))
        await settle_until(lambda: bool(started))
        if outcome == "failed":
            renderer.fail_on = 1
            release.set()
            assert (await drawing).status == "error"
        else:
            drawing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await drawing
    assert not await ctx.storage.keys("series.")
    assert (await draw(plugin, episode(new=NEW))).status == "ok"
    assert len((await ctx.storage.get("series.s1"))["episodes"]) == 1


async def test_missing_persistent_reference_keeps_episode_and_next_synopsis(comic, monkeypatch):
    plugin, ctx, renderer = comic

    async def missing(asset_id):
        raise KeyError(asset_id)

    with monkeypatch.context() as patch:
        patch.setattr(ctx.assets, "info", missing)
        first = await draw(plugin, episode(new=NEW))
    assert first.status == "ok" and len(first.assets) == 1
    saved = await ctx.storage.get("series.s1")
    assert saved["episodes"][0]["last_page"] is None
    assert (await works(plugin, "comics"))[0]["images"] == []
    second = await draw(plugin, episode(id="s1"))
    assert second.status == "ok" and len(second.assets) == 1
    assert renderer.requests[-1]["references"] == []
    assert saved["episodes"][0]["synopsis"] in renderer.requests[-1]["prompt"]


OUTLINE = [
    {"title": "纸港晨雾", "summary": "循纸鹤的影子找到钟楼", "episodes": 3},
    {"title": "灯塔夜航", "summary": "点亮一座沉睡的灯塔"},
]


async def create_main(plugin, **overrides):
    return await plugin.create_series(
        {"json": {**NEW, "where": "test_group", "outline": OUTLINE, **overrides}}
    )


async def update_series(plugin, **changes):
    return await plugin.set_series({"json": {"id": "s1", **changes}})


def context_for(conv, *, owner=False, budget=3000):
    return SimpleNamespace(
        conversation=conv,
        has_appearance=False,
        budget_chars=budget,
        actor=SimpleNamespace(role="owner") if owner else None,
    )


async def test_series_create_cli_feed_scope_and_zero_episodes(comic, capsys):
    plugin, ctx, renderer = comic
    manifest = json.loads((ROOT / "plugin.json").read_bytes())["contributes"]
    commands = {cmd["name"]: cmd for cmd in manifest["cli_commands"]}

    class Api:
        async def request(self, method, path, **kwargs):
            routes = manifest["api_routes"]
            (route,) = [r for r in routes if r["method"] == method and path.endswith(r["path"])]
            response = await getattr(plugin, route["handler"])(kwargs)
            return SimpleNamespace(
                json={"ok": response["status"] == 200, "result": response["json"]}
            )

    async def command(name, **kwargs):
        args = {"companion_id": "companion_a", **kwargs}
        cmd = commands[name]
        Draft202012Validator(cmd["args"]).validate(args)
        return await getattr(plugin, cmd["handler"])(args, Api())

    assert await command("series-create", **NEW, where="feed", outline=OUTLINE) == 0
    row = await ctx.storage.get("series.s1")
    assert row["arc"] == 1 and row["status"] == "active" and row["episodes"] == []
    assert (await works(plugin, "series"))[0]["progress"]["done"] == 0
    assert await command("series-list") == 0
    listing = capsys.readouterr().out
    assert "第 1/2 卷" in listing and "0 话" in listing and "动态" in listing
    assert OUTLINE[0]["summary"] not in listing
    group = sample_conversation()
    private = group.model_copy(update={"kind": "private", "conversation_id": "test_private"})
    for conv in (group, private):
        assert (await draw(plugin, episode(id="s1"), conversation=conv)).status == "error"
        assert NEW["title"] not in (await plugin.contribute(context_for(conv))).text
    assert not renderer.requests
    elsewhere = (await plugin.contribute(context_for(private, owner=True))).text
    assert elsewhere.splitlines()[-1] == "主线《纸船游记》动态，0 话"
    assert all(
        v not in elsewhere
        for v in ("s1", NEW["premise"], OUTLINE[0]["summary"], OUTLINE[1]["title"])
    )
    feed = group.model_copy(update={"channel_id": "fake", "conversation_id": "feed:fake"})
    assert "本卷已画 0 话" in (await plugin.contribute(context_for(feed))).text
    assert (await draw(plugin, episode(id="s1"), conversation=feed)).status == "ok"
    assert await command("series-set", id="s1", arc=2, outline=OUTLINE) == 0
    assert await command("series-list") == 0
    assert "第 2/2 卷" in capsys.readouterr().out


@pytest.mark.parametrize(
    "changes",
    [
        {"where": None},
        {"where": " "},
        {"where": "feed:fake"},
        {"where": {}},
        {"title": "灯" * 31},
        {"premise": "灯" * 301},
        {"outline": []},
        {"outline": None},
        {"outline": OUTLINE * 7},
        {"outline": [{}]},
        *[
            {"outline": [{**OUTLINE[0], **item}]}
            for item in (
                {"title": "卷" * 31},
                {"summary": "文" * 301},
                {"title": " "},
                {"episodes": 0},
                {"episodes": 21},
                {"episodes": True},
                {"episodes": 1.5},
                {"unexpected": "x"},
            )
        ],
    ],
)
async def test_main_story_validation(comic, changes):
    plugin, ctx, _ = comic
    assert (await create_main(plugin, **changes))["status"] == 400
    assert not await ctx.storage.keys("series.")


async def test_main_story_exclusivity_capacity_and_reactivation(comic):
    plugin, ctx, _ = comic
    ctx.config = {"max_active_series": 1}
    assert (await create_main(plugin))["status"] == 200
    full = await create_main(plugin, where="feed")
    assert full["status"] == 400 and "暂停" in full["json"]["description"]
    assert (await update_series(plugin, status="paused"))["status"] == 200
    assert (await create_main(plugin))["status"] == 400
    assert (await update_series(plugin, status="finished"))["status"] == 200
    assert (await create_main(plugin))["status"] == 200
    assert (await update_series(plugin, status="paused"))["status"] == 400
    assert (await plugin.set_series({"json": {"id": "s2", "status": "paused"}}))["status"] == 200
    assert (await update_series(plugin, status="active"))["status"] == 400
    assert (await ctx.storage.get("series.s1"))["status"] == "finished"


async def test_arc_end_success_failure_finale_and_ordinary_series(comic):
    plugin, ctx, renderer = comic
    assert (await create_main(plugin))["status"] == 200
    renderer.fail_on = 2
    story = episode(id="s1", arc_end=True)
    story["pages"].append({"panels": [panel()]})
    assert (await draw(plugin, story)).status == "error"
    saved = await ctx.storage.get("series.s1")
    assert saved["arc"] == 1 and not saved["episodes"]
    for n in (1, 2):
        assert (await draw(plugin, episode(id="s1", arc_end=True))).status == "ok"
        saved = await ctx.storage.get("series.s1")
        assert saved["episodes"][-1]["arc"] == n
        assert saved["status"] == ("active" if n == 1 else "finished")
        assert saved["arc"] == 2
    assert (await draw(plugin, episode(new=NEW))).status == "ok"
    count = len(renderer.requests)
    assert (await draw(plugin, episode(id="s2", arc_end=True))).status == "error"
    assert isinstance(await draw(plugin, episode(new=NEW, arc_end=True)), Denial)
    assert isinstance(await draw(plugin, episode(id="s2", arc_end="yes")), Denial)
    assert len(renderer.requests) == count


async def test_replace_outline_jump_and_concurrent_edit(comic):
    plugin, ctx, _ = comic
    await create_main(plugin)
    assert (await update_series(plugin, arc=2))["status"] == 200
    for changes in (
        {"outline": OUTLINE[:1]},
        {"arc": 0},
        {"arc": True},
        {"arc": 3},
        {"outline": []},
        {},
    ):
        assert (await update_series(plugin, **changes))["status"] == 400
    replacement = [*OUTLINE, {"title": "港口重逢", "summary": "旧友带着纸鹤归来"}]
    assert (await update_series(plugin, outline=replacement, arc=3))["status"] == 200
    async with blocked_render(comic) as (started, release, start):
        task = start(episode(id="s1"))
        await settle_until(lambda: bool(started))
        assert (await update_series(plugin, arc=1))["status"] == 400
        assert (await update_series(plugin, outline=OUTLINE))["status"] == 400
        release.set()
        assert (await task).status == "ok"
    row = await ctx.storage.get("series.s1")
    assert row["arc"] == row["episodes"][0]["arc"] == 3 and row["outline"] == replacement


@pytest.mark.parametrize("main", [True, False])
async def test_three_synopses_and_only_arc_title_in_prompt(comic, main):
    plugin, _, renderer = comic
    if main:
        await create_main(plugin)
    else:
        assert (await plugin.create_series({"json": {**NEW, "where": "test_group"}}))[
            "status"
        ] == 200
    for n in range(5):
        assert (await draw(plugin, episode(id="s1", synopsis=f"回忆{n}"))).status == "ok"
        prompt = renderer.requests[-1]["prompt"]
        assert re.findall(r"回忆\d", prompt) == [f"回忆{i}" for i in range(max(0, n - 3), n)]
        assert ("只用于衔接剧情，不画进本页" in prompt) == bool(n)
        assert (OUTLINE[0]["title"] in prompt) == main
        assert all(arc["summary"] not in prompt for arc in OUTLINE)
        assert OUTLINE[1]["title"] not in prompt


@pytest.mark.parametrize("kind, label", [("group", "群"), ("private", "私聊")])
async def test_correct_where_and_bind_only_after_success(comic, kind, label, capsys):
    plugin, ctx, renderer = comic
    await create_main(plugin, where="typo_chat")
    api = SimpleNamespace()

    async def request(method, path):
        return SimpleNamespace(json={"ok": True, "result": (await plugin.list_series({}))["json"]})

    api.request = request
    await plugin.series_list({"companion_id": "companion_a"}, api)
    listing = capsys.readouterr().out
    assert "typo_chat" in listing and "类型待定" in listing
    owner = sample_conversation().model_copy(
        update={"kind": "private", "conversation_id": "owner_dm"}
    )
    other = (await plugin.contribute(context_for(owner, owner=True))).text
    assert "未开始" in other and "typo_chat" not in other
    assert (await update_series(plugin, where="test_group"))["status"] == 200
    old = sample_conversation().model_copy(update={"conversation_id": "typo_chat"})
    assert (await draw(plugin, episode(id="s1"), conversation=old)).status == "error"
    conv = sample_conversation().model_copy(update={"kind": kind})
    renderer.fail_on = 1
    before = await ctx.storage.get("series.s1")
    assert (await draw(plugin, episode(id="s1"), conversation=conv)).status == "error"
    assert await ctx.storage.get("series.s1") == before
    assert (await draw(plugin, episode(id="s1"), conversation=conv)).status == "ok"
    await plugin.series_list({"companion_id": "companion_a"}, api)
    listing = capsys.readouterr().out
    assert label in listing and "类型待定" not in listing and "test_group" not in listing
    assert (await ctx.storage.get("series.s1"))["origin"]["kind"] == label
    rejected = await update_series(plugin, where="feed")
    assert rejected["status"] == 400 and "已画过的连载不能改归属" in rejected["json"]["description"]
    channel = conv.model_copy(update={"channel_id": "another_channel"})
    assert (await draw(plugin, episode(id="s1"), conversation=channel)).status == "error"


async def test_create_while_drawing_and_duplicate_main_on_update(comic):
    plugin, ctx, _ = comic
    ctx.config = {"max_active_series": 2}
    async with blocked_render(comic) as (started, release, start):
        drawing = start(episode(new=NEW))
        await settle_until(lambda: bool(started))
        assert (await create_main(plugin, where="feed"))["status"] == 200
        assert (await create_main(plugin))["status"] == 400
        release.set()
        assert (await drawing).status == "ok"
    assert (await update_series(plugin, outline=OUTLINE))["status"] == 200
    assert (await plugin.set_series({"json": {"id": "s2", "where": "test_group"}}))["status"] == 400
    assert (await draw(plugin, episode(id="s1", arc_end=True))).status == "ok"
    assert (await ctx.storage.get("series.s1"))["arc"] == 2


@pytest.mark.parametrize(
    "where",
    [
        "feed",
        "test_group",
        "remote:fictional",
        "灯" * 128,
        "",
        "test room",
        "room\n",
        "灯" * 129,
        "feed:any",
    ],
)
async def test_where_format_for_create_and_set(comic, where):
    plugin, _, _ = comic
    valid = where in {"feed", "test_group", "remote:fictional", "灯" * 128}
    result = await create_main(plugin, where=where)
    assert result["status"] == (200 if valid else 400)
    if not valid:
        await create_main(plugin)
    assert (await update_series(plugin, where=where))["status"] == (200 if valid else 400)


async def test_main_block_progress_order_and_all_compression_levels(comic):
    plugin, ctx, _ = comic
    stage = "风" * 260
    ctx.config = {"stage": stage}
    premise = "海" * 220
    summary = "灯" * 210
    await create_main(
        plugin, premise=premise, outline=[{**OUTLINE[0], "summary": summary}, OUTLINE[1]]
    )
    await ctx.storage.set(
        "character.sprout", character(personality="喜欢押韵", relation="同船伙伴")
    )
    await draw(plugin, episode(new={"title": "普通纸船", "premise": "港口练习"}))
    for i in range(1, 4):
        await draw(plugin, episode(id="s1", synopsis=f"启程{i}" + "星" * 65))
    req = context_for(sample_conversation())
    full = (await plugin.contribute(req)).text
    first = "主线《纸船游记》（s1）：第 1/2 卷「纸港晨雾」，本卷已画 3 话（计划约 3 话）。共 3 话。"
    regular = "s2《普通纸船》1 话：纸船找到了港口"
    assert (
        first + "\n基本设定：" + premise + "\n本卷大纲：" + summary + "\n下一卷：「灯塔夜航」"
        in full
    )
    assert full.index(first) < full.index(regular)
    assert all(f"启程{i}" + "星" * 57 in full for i in range(1, 4)) and "星" * 58 not in full
    expected = full
    for missing, kept in [
        (["启程1", "启程2"], ["启程3", premise, summary]),
        ([premise, summary], [premise[:120], summary[:120], regular]),
        (["纸船找到了港口", "启程3"], ["喜欢押韵", "本卷大纲"]),
        (["喜欢押韵", "同船伙伴"], [stage, "花店"]),
        ([stage], [stage[:150], "花店", "本卷大纲"]),
        (
            ["花店", "本卷大纲", "基本设定", "下一卷", "最近几话", "arc_end"],
            [first, "嫩芽", stage[:150]],
        ),
    ]:
        req.budget_chars = len(expected) - 1
        expected = (await plugin.contribute(req)).text
        assert all(s not in expected for s in missing) and all(s in expected for s in kept)
        assert len(expected) <= req.budget_chars
    req.budget_chars = len(expected) - 1
    short = (await plugin.contribute(req)).text
    assert first in short and "舞台" not in short
    assert (await update_series(plugin, arc=2))["status"] == 200
    ctx.config = {}
    req.budget_chars = 2200
    last = (await plugin.contribute(req)).text
    assert "第 2/2 卷「灯塔夜航」，本卷已画 0 话。共 3 话。" in last
    assert "计划约" not in last and "下一卷" not in last and regular in last
