"""漫画工具、可见角色段落和本机导入命令。"""

import asyncio
import hashlib
import json
from collections import Counter

from clytie.sdk.immutable import thaw
from clytie.sdk.types import ContextSection

from .imports import import_command, process
from .media import typeset
from .series import Series, belongs_to, main_block, origin
from .storyboard import ComicTool, visible

STAGE_NOTE = (
    "小剧场默认在这个舞台上演；独立短篇和每日一报也可以换别的场景。"
    "舞台只是漫画里的设定，聊天时不把它当成自己真实的经历。"
)


def recent_key(conversation):
    source = json.dumps([conversation.channel_id, conversation.conversation_id]).encode()
    return "recent." + hashlib.sha256(source).hexdigest()


def recent_text(rows, budget=None):
    heading = "\n最近画过的："
    if not rows or (budget is not None and budget <= len(heading)):
        return ""
    lines = []
    for row in reversed(rows):
        panels = "、".join(map(str, row["panels"]))
        lines.append(f"{row['date']} · {panels} 格 · {row['scene']} · {row['title']}")
    if budget is not None and sum(len(line) + 1 for line in lines) > budget - len(heading):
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
        self.series = Series(ctx)
        self.series_lock = asyncio.Lock()
        await ctx.clock.sleep(0)

    async def stop(self):
        await self.ctx.clock.sleep(0)

    def create_draw(self):
        return ComicTool(self)

    async def record_comic(self, conversation, story, series, registered, started, cancel):
        pages = story["pages"]
        now = self.ctx.clock.now().astimezone(self.ctx.clock.local_tz)
        row = {
            "date": now.date().isoformat(),
            "title": story["title"],
            "scene": pages[0]["panels"][0]["scene"][:20],
            "panels": [len(page["panels"]) for page in pages],
        }
        scene = origin(conversation)["kind"]
        if scene == "私聊" and conversation.scene == "owner_private":
            scene = "主人私聊"
        work = {
            "title": story["title"][:200],
            "at": now.isoformat(),
            "pages": len(pages),
            "seconds": round(self.ctx.clock.monotonic() - started),
            "scene": scene,
            "series": {"id": series["id"], "title": series["title"]} if series else None,
            "images": [ref.asset_id for ref in registered if ref is not None],
        }
        key = recent_key(conversation)
        async with self.recent_lock:
            previous = await self.ctx.storage.get(key) or []
            await self.ctx.storage.set(key, [*previous[-4:], row])
            works = await self.ctx.storage.get("works") or []
            cancel.raise_if_cancelled()
            await self.ctx.storage.set("works", [work, *works[:19]])

    async def contribute(self, request):
        if request.budget_chars <= 0:
            return None
        conversation = request.conversation
        cid = conversation.conversation_id if conversation else None
        roles = []
        for key in await self.ctx.storage.keys("character."):
            role = await self.ctx.storage.get(key)
            if role and visible(role, cid):
                roles.append(role)
        status = "self 可用。" if request.has_appearance else "self 无形象资料。"
        rows = await self.ctx.storage.get(recent_key(conversation)) if conversation else []
        here, elsewhere = [], []
        main = None
        if conversation:
            actor = getattr(request, "actor", None)
            owner_private = (
                conversation.kind == "private" and actor is not None and actor.role == "owner"
            )
            for row in await self.series.rows():
                if row["status"] != "active":
                    continue
                count = len(row["episodes"])
                if belongs_to(row["origin"], conversation):
                    if row.get("outline"):
                        main = row
                    else:
                        synopsis = row["episodes"][-1]["synopsis"][:60] if count else ""
                        here.append((f"{row['id']}《{row['title']}》{count} 话", synopsis))
                elif owner_private:
                    mark = "主线" if row.get("outline") else ""
                    elsewhere.append(f"{mark}《{row['title']}》{row['origin']['kind']}，{count} 话")

        def build(level, budget=None):
            # C3c first shortens the recap, then the premise and outline. C3b follows.
            synopses, details, names_only = level < 3, level < 4, level >= 6
            lines = [status]
            for role in roles:
                label = role["name"]
                if not names_only:
                    label += f"（{role['character_id']}）" + "、".join(role["keywords"])
                if details:
                    for field in ("personality", "relation"):
                        if role.get(field):
                            label += "；" + role[field][:40]
                lines.append(label)
            roster = "\n".join(lines)
            series_lines = [
                title + ("：" + synopsis if synopses and synopsis else "")
                for title, synopsis in here
            ]
            if main:
                series_lines.insert(0, main_block(main, level))
            series_lines.extend(elsewhere)
            listing = "\n连载中：\n" + "\n".join(series_lines) if series_lines else ""
            recent = recent_text(rows, budget)
            if names_only and budget is not None:
                # Keep space for recent titles and series when even the short roster is long.
                available = max(0, budget - len(listing))
                recent = recent_text(rows, available - min(len(roster), available // 2))
                roster = roster[: max(0, available - len(recent))]
            return roster + recent + listing

        stage = self.ctx.config.get("stage", "")
        if stage or main:
            budget = min(2200, request.budget_chars)
            for level in range(0 if main else 2, 7):
                text = build(level)
                if stage:
                    setting = stage if level < 5 else stage[:150]
                    text = f"舞台：{setting}\n{STAGE_NOTE}\n{text}"
                if len(text) <= budget:
                    return ContextSection(title="漫画角色表", text=text, priority=100)

        # C3 fallback omits the whole stage. Preserve the main heading before trimming.
        budget = min(1200, request.budget_chars)
        for level in (6,) if main else (2, 3, 4, 6):
            text = build(level, budget=budget)
            if len(text) <= budget:
                break
        return ContextSection(title="漫画角色表", text=text[:budget], priority=100)

    async def comics_panel(self, request):
        items = []
        occurrences = Counter()
        for work in await self.ctx.storage.get("works") or []:
            series = work["series"]
            badge = f"连载 {series['id']}《{series['title']}》" if series else "短篇"
            minutes, seconds = divmod(work["seconds"], 60)
            elapsed = (f"{minutes} 分钟" if minutes else "") + (
                f"{seconds} 秒" if seconds or not minutes else ""
            )
            digest = hashlib.sha256(json.dumps(work, sort_keys=True).encode()).hexdigest()
            occurrences[digest] += 1
            items.append(
                {
                    "id": f"{digest}-{occurrences[digest]}",
                    "title": work["title"],
                    "at": work["at"],
                    "images": work["images"],
                    "meta": [f"{work['pages']} 页", f"用时 {elapsed}"],
                    "badges": [work["scene"], badge],
                }
            )
        return {"status": 200, "json": {"items": items}}

    async def series_panel(self, request):
        statuses = {"active": "连载中", "paused": "暂停", "finished": "完结"}
        items = []
        for row in (await self.series.rows())[:100]:
            last = row["episodes"][-1] if row["episodes"] else None
            date = last["date"] if last else "未开画"
            items.append(
                {
                    "id": row["id"],
                    "title": row["title"],
                    "subtitle": f"{row['id']} · {date} · {row['origin']['kind']}",
                    "text": "上一话：" + last["synopsis"] if last else "尚未画第一话。",
                    "chips": [statuses[row["status"]]],
                    "progress": {"done": len(row["episodes"])},
                }
            )
        return {"status": 200, "json": {"items": items}}

    async def cast_panel(self, request):
        items = []
        for key in (await self.ctx.storage.keys("character."))[:100]:
            role = await self.ctx.storage.get(key)
            refs = role.get("references", [])
            scopes = role.get("conversations")
            scope = "所有会话" if scopes is None else f"限定 {len(scopes)} 个会话"
            text = "\n".join(
                label + "　" + role[field][:80]
                for field, label in (("personality", "性格"), ("relation", "关系"))
                if role.get(field)
            )
            item = {
                "id": key.removeprefix("character."),
                "title": role["name"][:200],
                "subtitle": f"{scope} · {len(refs)} 张参考图",
                "chips": [word[:200] for word in role["keywords"][:8]],
            }
            if text:
                item["text"] = text
            if refs:
                item["image"] = refs[0]["asset_id"]
            items.append(item)
        return {"status": 200, "json": {"items": items}}

    async def list_series(self, request):
        rows = []
        for row in await self.series.rows():
            owner = row["origin"]
            label = owner["kind"]
            if label == "未开始":
                label = f"{owner['where']}（类型待定）"
            rows.append(
                {
                    "id": row["id"],
                    "title": row["title"],
                    "status": row["status"],
                    "origin": label,
                    "episodes": len(row["episodes"]),
                    "updated": row["episodes"][-1]["date"] if row["episodes"] else "—",
                    "arc": row["arc"] if row.get("outline") else None,
                    "arcs": len(row.get("outline", [])),
                }
            )
        return {"status": 200, "json": {"series": rows}}

    async def create_series(self, request):
        async with self.series_lock:
            try:
                series_id = await self.series.create(request["json"])
            except ValueError as exc:
                return {"status": 400, "json": {"description": str(exc)}}
        return {
            "status": 200,
            "json": {"id": series_id, "description": f"已创建连载 {series_id}。"},
        }

    async def set_series(self, request):
        async with self.series_lock:
            try:
                await self.series.update(request["json"])
            except ValueError as exc:
                return {"status": 400, "json": {"description": str(exc)}}
        return {"status": 200, "json": {"description": "已更新连载。"}}

    async def series_list(self, args, api):
        path = f"/api/v1/companions/{args['companion_id']}/plugins/comic-maker/series"
        response = await api.request("GET", path)
        if not response.json["ok"]:
            return 1
        for row in response.json["result"]["series"]:
            progress = f" 第 {row['arc']}/{row['arcs']} 卷" if row.get("arc") else ""
            print(
                f"{row['id']} 《{row['title']}》 {row['status']} {row['origin']} "
                f"{row['episodes']} 话 {row['updated']}{progress}"
            )
        return 0

    async def series_create(self, args, api):
        return await self.change_series(args, api, "create")

    async def series_set(self, args, api):
        return await self.change_series(args, api, "status")

    async def change_series(self, args, api, action):
        path = f"/api/v1/companions/{args['companion_id']}/plugins/comic-maker/series/{action}"
        data = {k: v for k, v in args.items() if k != "companion_id"}
        response = await api.request("POST", path, json=data)
        print((response.json.get("result") or {}).get("description", "未能更新连载。"))
        return 0 if response.json["ok"] else 1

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
