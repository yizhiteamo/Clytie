"""漫画工具、可见角色段落和本机导入命令。"""

import asyncio
import hashlib
import json

from clytie.sdk.immutable import thaw
from clytie.sdk.types import ContextSection

from .imports import import_command, process
from .media import typeset
from .storyboard import ComicTool, visible


def recent_key(conversation):
    source = json.dumps([conversation.channel_id, conversation.conversation_id]).encode()
    return "recent." + hashlib.sha256(source).hexdigest()


def recent_text(rows, budget):
    heading = "\n最近画过的："
    if not rows or budget <= len(heading):
        return ""
    lines = []
    for row in reversed(rows):
        panels = "、".join(map(str, row["panels"]))
        lines.append(f"{row['date']} · {panels} 格 · {row['scene']} · {row['title']}")
    if sum(len(line) + 1 for line in lines) > budget - len(heading):
        # Share the remaining space so one long title cannot hide the other comics.
        width = (budget - len(heading)) // len(lines) - 1
        if width <= 0:
            return ""
        lines = [line[:width] for line in lines]
    return heading + "\n" + "\n".join(lines)


class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        self.import_lock = asyncio.Lock()
        self.recent_lock = asyncio.Lock()
        await ctx.clock.sleep(0)

    async def stop(self):
        await self.ctx.clock.sleep(0)

    def create_draw(self):
        return ComicTool(self)

    async def record_comic(self, conversation, story):
        pages = story["pages"]
        row = {
            "date": self.ctx.clock.now().astimezone(self.ctx.clock.local_tz).date().isoformat(),
            "title": story["title"],
            "scene": pages[0]["panels"][0]["scene"][:20],
            "panels": [len(page["panels"]) for page in pages],
        }
        key = recent_key(conversation)
        async with self.recent_lock:
            previous = await self.ctx.storage.get(key) or []
            await self.ctx.storage.set(key, [*previous[-4:], row])

    async def contribute(self, request):
        budget = min(600, request.budget_chars)
        if budget <= 0:
            return None
        cid = request.conversation.conversation_id if request.conversation else None
        full, brief = [], []
        for key in await self.ctx.storage.keys("character."):
            role = await self.ctx.storage.get(key)
            if role is None or not visible(role, cid):
                continue
            name = f"{role['name']}（{role['character_id']}）"
            brief.append(role["name"])
            full.append(name + ("：" + "、".join(role["keywords"]) if role["keywords"] else ""))
        status = "self 可用。" if request.has_appearance else "self 无形象资料。"
        recent = ""
        if request.conversation is not None:
            rows = await self.ctx.storage.get(recent_key(request.conversation))
            name_chars = min(len("；".join(brief)), budget // 2)
            recent = recent_text(rows, budget - len(status) - name_chars)
        roster_budget = budget - len(recent)
        if len(status + "；".join(full)) <= roster_budget:
            text = status + "；".join(full)
        else:
            text = status
            for item in brief:
                label = item if text == status else "；" + item
                if len(text) + len(label) <= roster_budget:
                    text += label
        return ContextSection(title="漫画角色表", text=text[:roster_budget] + recent, priority=100)

    async def decorate(self, asset, title, number):
        ctx = self.ctx
        if not ctx.config.get("header_footer", True):
            return asset
        title_info = await ctx.storage.get("font.title")
        caption_info = await ctx.storage.get("font.caption")
        if not (title_info and caption_info):
            return asset
        data = await ctx.assets.read(asset.asset_id)
        directory = ctx.storage.path / "fonts"
        date = ctx.clock.now().astimezone(ctx.clock.local_tz).date().isoformat()
        output = await asyncio.to_thread(
            typeset,
            data,
            title,
            number,
            date,
            ctx.config.get("footer_text", ""),
            directory / title_info["filename"],
            directory / caption_info["filename"],
        )
        return await ctx.asset_writer.put(output, "image/png", "comic-maker")

    async def import_preview(self, request):
        try:
            entry = json.loads(request["query"]["entry"])
            return await process(self.ctx, entry, commit=False)
        except (ValueError, KeyError, TypeError) as exc:
            return {"status": 400, "json": {"description": str(exc)}}

    async def import_commit(self, request):
        async with self.import_lock:
            try:
                return await process(self.ctx, thaw(request["json"]), commit=True)
            except (ValueError, KeyError, TypeError) as exc:
                return {"status": 400, "json": {"description": str(exc)}}

    async def character_import(self, args, api):
        return await import_command("character", args, api)

    async def character_set(self, args, api):
        return await import_command("character", args, api)

    async def font_import(self, args, api):
        return await import_command("font", args, api)
