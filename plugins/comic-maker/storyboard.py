"""检查全部分镜后才允许进行第一笔画图调用。"""

import asyncio
import hashlib
import json
from dataclasses import dataclass

from clytie.sdk.context import ServiceUnavailable
from clytie.sdk.immutable import thaw
from clytie.sdk.types import AssetRef, Denial, ErrorInfo, Plan, ToolResult

from .imports import character_key
from .references import page_references
from .series import check_options

DEFAULT_STYLE = "Q 版二次元，浅色、干净线稿、平涂，搭配表情符号和效果线。"
OCCLUSION = (
    "参考图展示的是角色没有遮挡时的样子。在每一格里按服装、姿势和视角自然遮挡，"
    "遵循透视和物理：穿在外面的衣服会盖住身上的特征，被盖住的地方把衣服撑起，有开口才露出来。"
)
LAYOUT = (
    "竖版约 2:3。按本页实际格数分格，每页 1–10 格，通常 4–9 格，格子大小随情节变化，高潮可用全宽格或特写。"
    "日常小剧场，由铺垫发展到反转或吐槽。同场景保持背景一致，角色标志保持一致。"
    "画出指定分格、对话框和准确台词，短句一般不超过两行，每行约六至八字。拟声词画在画面里。"
    "不画真人长相，新闻中的真人由角色转述，必要时画不露脸的剪影。"
)


SIZES = {
    "wide": "全宽横格，单独占一行",
    "tall": "竖长格，在一侧占两行高",
    "large": "大格，占一行的大部分宽度",
    "small": "小格",
    "inset": "插入的小格",
    "borderless": "无边框，画面铺开",
}


def layout_description(page):
    panels = page["panels"]
    parts = [f"本页 {len(panels)} 格，从上到下、从左到右排列。"]
    if any("size" in p for p in panels):
        for i, p in enumerate(panels, 1):
            size = SIZES.get(p.get("size"), "由画面安排")
            if p.get("size") == "inset":
                size += f"，压在第 {i - 1} 格的一角"
            parts.append(f"第 {i} 格：{size}。")
    else:
        parts.append("按本页格数分格，格子大小随情节变化，不要排成整齐的网格。")
    if page.get("layout"):
        parts.append("另外：" + page["layout"])
    return "".join(parts)


def nonempty(text):
    return isinstance(text, str) and bool(text.strip())


def check_story(args, config):
    if not nonempty(args.get("title")) or ("style" in args and not nonempty(args["style"])):
        raise ValueError("标题和画风须为非空文字。")
    if "series" in args:
        check_options(args["series"])
    pages = args.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError("至少需要第 1 页分镜。")
    limit = min(10, config.get("max_pages", 10))
    if len(pages) > limit:
        raise ValueError(f"第 {limit + 1} 页超出 {limit} 页上限。")
    for n, page in enumerate(pages, 1):
        prefix = f"第 {n} 页"
        panels = page.get("panels") if isinstance(page, dict) else None
        if not isinstance(panels, list) or not panels:
            raise ValueError(prefix + "至少需要一格。")
        if "continues" in page and not isinstance(page["continues"], bool):
            raise ValueError(prefix + "的 continues 须为布尔值。")
        if "layout" in page and (not isinstance(page["layout"], str) or len(page["layout"]) > 100):
            raise ValueError(prefix + "版式说明最多 100 字。")
        if len(panels) > min(10, config.get("max_panels", 10)):
            raise ValueError(prefix + "分格数超出上限。")
        for i, panel in enumerate(panels, 1):
            where = f"{prefix}第 {i} 格"
            if not isinstance(panel, dict) or not nonempty(panel.get("scene")):
                raise ValueError(where + "需要场景和动作。")
            if "size" in panel and (
                not isinstance(panel["size"], str) or panel["size"] not in SIZES
            ):
                raise ValueError(where + "的大小无效。")
            if i == 1 and panel.get("size") == "inset":
                raise ValueError(where + "不能是插入格。")
            cast = panel.get("characters")
            if not isinstance(cast, list) or not all(nonempty(role) for role in cast):
                raise ValueError(where + "需要角色 ID 列表。")
            if "sfx" in panel and not nonempty(panel["sfx"]):
                raise ValueError(where + "拟声词须为非空文字。")
            if not isinstance(panel.get("dialogue"), list):
                raise ValueError(where + "需要台词列表。")
            for line in panel["dialogue"]:
                if not isinstance(line, dict) or not nonempty(line.get("text")):
                    raise ValueError(where + "需要台词文字。")
                if len(line["text"]) > config.get("max_dialogue_chars", 30):
                    raise ValueError(where + "台词过长。")
                if not nonempty(line.get("speaker")):
                    raise ValueError(where + "每句台词都需要说话人。")


def visible(role, conversation_id):
    scopes = role.get("conversations")
    return scopes is None or conversation_id in scopes


def cast_of(page):
    return list(dict.fromkeys(role for panel in page["panels"] for role in panel["characters"]))


def render_prompt(story, n, cast, descriptions, style, labels):
    lines = [
        "画出一整页漫画。",
        LAYOUT,
        layout_description(story["pages"][n - 1]),
        f"画风：{style}",
        f"漫画标题：{story['title']}（第 {n} 页）",
        "角色资料：" + json.dumps({r: descriptions[r] for r in cast}, ensure_ascii=False),
        "所附参考图依次为：" + "、".join(labels),
    ]
    if labels:
        lines.append(OCCLUSION)
    if n > 1:
        last_panel = story["pages"][n - 2]["panels"][-1]
        continuity = {key: last_panel[key] for key in ("scene", "dialogue")}
        lines.append(
            "上一页最后一格（只用于衔接，不画进本页）："
            + json.dumps(continuity, ensure_ascii=False)
        )
    lines.append(
        "逐格分镜（含说话人及台词原文）："
        + json.dumps(story["pages"][n - 1]["panels"], ensure_ascii=False)
    )
    return "\n".join(lines)


@dataclass
class RenderedPage:
    original: AssetRef
    decorated: AssetRef
    summary: str


class PageError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


async def registered_page(ctx, asset):
    # image.render 返回的临时授权不能保存。通过内容摘要向本伴侣的资产登记核实。
    try:
        data = await ctx.assets.read(asset.asset_id)
        return await ctx.assets.info(hashlib.sha256(data).hexdigest())
    except (ValueError, OSError, KeyError):
        return None


async def render_pages(pages, parallel, render, cancel):
    # Page numbers are one-based. Preserve their order when selecting ready pages.
    waiting = {n: n - 1 if page.get("continues") else 1 for n, page in enumerate(pages, 1)}
    waiting[1] = None
    completed = {}
    running = {}
    cancelled = asyncio.create_task(cancel.wait())
    try:
        while waiting or running:
            cancel.raise_if_cancelled()
            for n, reference in list(waiting.items()):
                if len(running) == parallel:
                    break
                if reference is not None and reference not in completed:
                    continue
                original = completed[reference].original if reference is not None else None
                task = asyncio.create_task(render(n, original))
                running[task] = n
                del waiting[n]
            done, _ = await asyncio.wait([*running, cancelled], return_when=asyncio.FIRST_COMPLETED)
            cancel.raise_if_cancelled()
            for task in done:
                n = running.pop(task)
                completed[n] = task.result()
        return [completed[n] for n in range(1, len(pages) + 1)]
    finally:
        for task in (*running, cancelled):
            task.cancel()
        await asyncio.gather(*running, cancelled, return_exceptions=True)


class ComicTool:
    def __init__(self, plugin):
        self.plugin = plugin

    def idempotency_key(self, call, inv):
        return hashlib.sha256(
            f"{inv.companion_id}:{inv.trace_id}:{call.call_id}".encode()
        ).hexdigest()

    async def prepare(self, call, inv):
        await self.plugin.ctx.clock.sleep(0)
        args = thaw(call.arguments)
        try:
            check_story(args, self.plugin.ctx.config)
        except ValueError as exc:
            return Denial(reason_code="invalid_request", message_for_model=str(exc))
        return Plan(
            summary=f"绘制 {len(args['pages'])} 页漫画",
            heavy=True,
            data={"call_id": call.call_id, "story": args},
        )

    async def load_cast(self, pages, inv):
        ctx = self.plugin.ctx
        descriptions, portraits, names = {}, {}, {}
        for n, page in enumerate(pages, 1):
            for role in cast_of(page):
                if role in portraits:
                    continue
                if role == "self":
                    appearance = await ctx.appearance.current()
                    if not (appearance.description.strip() or appearance.references):
                        raise ValueError(f"第 {n} 页使用 self，但伴侣还没有形象资料。")
                    descriptions[role] = appearance.description
                    portraits[role] = list(appearance.references)
                    names[role] = "self"
                else:
                    entry = await ctx.storage.get(character_key(role))
                    if entry is None:
                        raise ValueError(f"第 {n} 页使用了未知角色 {role}。")
                    if not visible(entry, inv.conversation.conversation_id):
                        raise ValueError(f"第 {n} 页角色 {role} 不允许在当前会话使用。")
                    descriptions[role] = entry["name"] + "：" + entry["description"]
                    portraits[role] = [AssetRef.model_validate(r) for r in entry["references"]]
                    names[role] = entry["name"]
        return descriptions, portraits, names

    async def execute(self, plan, inv, cancel):
        story = thaw(plan.data["story"])
        if "series" not in story:
            return await self.draw_pages(plan, story, inv, cancel, None)
        async with self.plugin.series_lock:
            cancel.raise_if_cancelled()
            try:
                row = await self.plugin.series.reserve(story["series"], inv.conversation)
            except ValueError as exc:
                return failure(plan.data["call_id"], "invalid_request", str(exc))
        try:
            return await self.draw_pages(plan, story, inv, cancel, row)
        finally:
            # No await: cancellation also releases the slot before another task can run.
            self.plugin.series.release(row["id"])

    async def draw_pages(self, plan, story, inv, cancel, row):
        ctx = self.plugin.ctx
        started = ctx.clock.monotonic()
        cancel.raise_if_cancelled()
        call_id = plan.data["call_id"]
        try:
            descriptions, portraits, names = await self.load_cast(story["pages"], inv)
        except ValueError as exc:
            return failure(call_id, "invalid_request", str(exc))
        service = ctx.services.get("image.render")
        if service is None:
            return failure(call_id, "unavailable", "画图服务不可用。")
        style = story.get("style", ctx.config.get("style", DEFAULT_STYLE))

        previous = row["episodes"][-1] if row and row["episodes"] else None
        last_page = None
        if previous and previous["last_page"] is not None:
            try:
                ref = AssetRef.model_validate(previous["last_page"])
                await ctx.assets.read(ref.asset_id)
                last_page = ref
            except (KeyError, OSError, ValueError):
                pass

        async def render(n, reference):
            cancel.raise_if_cancelled()
            page = story["pages"][n - 1]
            cast = cast_of(page)
            if n == 1:
                reference = last_page
            selected, missing = page_references(page["panels"], portraits, reference)
            labels = []
            if reference is not None:
                labels.append(
                    "上一话最后一页（画风）"
                    if n == 1
                    else "上一页（画风和衔接）"
                    if page.get("continues")
                    else "第 1 页（画风）"
                )
            for ref in selected[len(labels) :]:
                labels.append(" / ".join(r for r in cast if ref in portraits[r]))
            prompt = render_prompt(story, n, cast, descriptions, style, labels)
            if row and row.get("outline"):
                prompt += "\n当前卷名：" + row["outline"][row["arc"] - 1]["title"]
            if previous:
                prompt += "\n最近几话梗概（只用于衔接剧情，不画进本页）：\n" + "\n".join(
                    f"第 {item['number']} 话：{item['synopsis']}" for item in row["episodes"][-3:]
                )
            try:
                result = await service.call(
                    "render",
                    {
                        "prompt": prompt,
                        "size": "1024x1536",
                        "references": [r.model_dump(mode="json") for r in selected],
                    },
                )
            except ServiceUnavailable as exc:
                raise PageError("unavailable", f"第 {n} 页画图服务不可用。") from exc
            cancel.raise_if_cancelled()
            if "error" in result:
                code = result["error"]
                raise PageError(code, f"第 {n} 页绘制失败（{code}）。")
            try:
                original = AssetRef.model_validate(thaw(result["asset"]))
                decorated = await self.plugin.decorate(original, story["title"], n)
            except (KeyError, ValueError, OSError) as exc:
                raise PageError("invalid_page", f"第 {n} 页的图片无法读取或排版。") from exc
            line = f"第 {n} 页：" + ("、".join(names[r] for r in cast) or "无角色")
            if missing:
                line += "；未附参考图：" + "、".join(missing)
            return RenderedPage(original, decorated, line)

        try:
            pages = await render_pages(
                story["pages"], ctx.config.get("max_parallel_pages", 2), render, cancel
            )
        except PageError as exc:
            return failure(call_id, exc.code, str(exc))
        cancel.raise_if_cancelled()
        registered = []
        for page in pages:
            registered.append(await registered_page(ctx, page.decorated))
            cancel.raise_if_cancelled()
        serial_note = ""
        if row is not None:
            persistent = registered[-1]
            if pages[-1].original != pages[-1].decorated:
                persistent = await registered_page(ctx, pages[-1].original)
            async with self.plugin.series_lock:
                cancel.raise_if_cancelled()
                number = await self.plugin.series.finish(row["id"], story, descriptions, persistent)
            serial_note = f" {row['id']}《{row['title']}》第 {number} 话。"
        await self.plugin.record_comic(inv.conversation, story, row, registered, started, cancel)
        return ToolResult(
            call_id=call_id,
            status="ok",
            assets=[page.decorated for page in pages],
            data={},
            content=f"共 {len(pages)} 页。{serial_note}\n"
            + "\n".join(page.summary for page in pages),
        )


def failure(call_id, code, message):
    return ToolResult(
        call_id=call_id,
        status="denied" if code == "denied" else "error",
        content=message,
        data={},
        error=ErrorInfo(code=code, message=message),
    )
