"""连载按会话归属；每一话只在整部漫画画完后保存。"""

import re
from dataclasses import dataclass


def check_options(options):
    def text(value, limit):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= limit

    if not isinstance(options, dict) or options.keys() - {"new", "id", "synopsis", "finale"}:
        raise ValueError("连载参数无效。")
    if not text(options.get("synopsis"), 200) or not isinstance(options.get("finale", False), bool):
        raise ValueError("需要最多 200 字的本话梗概，finale 须为布尔值。")
    if ("new" in options) == ("id" in options):
        raise ValueError("请指定新连载设定或已有连载编号。")
    if "new" in options:
        new = options["new"]
        if (
            not isinstance(new, dict)
            or new.keys() != {"title", "premise"}
            or not text(new["title"], 30)
            or not text(new["premise"], 300)
        ):
            raise ValueError("新连载须有最多 30 字的名字和最多 300 字的设定。")
    elif not isinstance(options["id"], str) or not re.fullmatch(r"s[1-9][0-9]*", options["id"]):
        raise ValueError("连载编号无效。")


def origin(conversation):
    return {
        "channel_id": conversation.channel_id,
        "conversation_id": conversation.conversation_id,
        "kind": "动态"
        if conversation.conversation_id.startswith("feed:")
        else "私聊"
        if conversation.kind == "private"
        else "群",
    }


@dataclass
class Reservation:
    row: dict
    status_set: bool = False


class Series:
    def __init__(self, ctx):
        self.ctx = ctx
        self.reservations: dict[str, Reservation] = {}

    async def rows(self):
        return [await self.ctx.storage.get(k) for k in await self.ctx.storage.keys("series.")]

    async def check_capacity(self, series_id=None):
        active = {row["id"] for row in await self.rows() if row["status"] == "active"}
        # New and resuming series claim a slot before their first write.
        active.update(self.reservations)
        if series_id not in active and len(active) >= self.ctx.config.get("max_active_series", 3):
            raise ValueError("连载中已满，请先完结一部，或者画独立短篇。")

    async def reserve(self, options, conversation):
        owner = origin(conversation)
        if "new" in options:
            await self.check_capacity()
            keys = await self.ctx.storage.keys("series.")
            ids = {k.removeprefix("series.") for k in keys} | self.reservations.keys()
            number = max((int(series_id[1:]) for series_id in ids), default=0) + 1
            row = {
                **options["new"],
                "id": f"s{number}",
                "origin": owner,
                "characters": [],
                "episodes": [],
                "status": "active",
            }
        else:
            series_id = options["id"]
            pending = self.reservations.get(series_id)
            if pending and pending.row["origin"] == owner:
                raise ValueError("这部连载正在画。")
            row = await self.ctx.storage.get("series." + series_id)
            if not row or row["origin"] != owner or row["status"] == "finished":
                raise ValueError("当前会话没有可以用这个编号续画的连载。")
            if row["status"] == "paused":
                await self.check_capacity()
        self.reservations[row["id"]] = Reservation(row)
        return row

    def release(self, series_id):
        self.reservations.pop(series_id)

    async def finish(self, series_id, story, cast, last_page):
        pending = self.reservations[series_id]
        row = await self.ctx.storage.get("series." + series_id) or pending.row
        row["characters"] = list(dict.fromkeys([*row["characters"], *cast]))
        if story["series"].get("finale"):
            row["status"] = "finished"
        elif not pending.status_set:
            row["status"] = "active"
        row["episodes"].append(
            {
                "number": len(row["episodes"]) + 1,
                "date": self.ctx.clock.now().astimezone(self.ctx.clock.local_tz).date().isoformat(),
                "title": story["title"],
                "synopsis": story["series"]["synopsis"],
                "last_page": last_page.model_dump(mode="json") if last_page else None,
            }
        )
        await self.ctx.storage.set("series." + series_id, row)
        return len(row["episodes"])

    async def set_status(self, series_id, status):
        if not isinstance(series_id, str) or not re.fullmatch(r"s[1-9][0-9]*", series_id):
            raise ValueError("连载编号无效。")
        row = await self.ctx.storage.get("series." + series_id)
        if not row or status not in ("active", "paused", "finished"):
            raise ValueError("连载编号或状态无效。")
        if status == "active" and row["status"] != "active":
            await self.check_capacity(series_id)
        row["status"] = status
        await self.ctx.storage.set("series." + series_id, row)
        if series_id in self.reservations:
            self.reservations[series_id].status_set = True
