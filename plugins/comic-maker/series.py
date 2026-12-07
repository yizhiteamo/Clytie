"""连载按会话归属；每一话只在整部漫画画完后保存。"""

import re
from dataclasses import dataclass


def text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def check_premise(new):
    if (
        not isinstance(new, dict)
        or new.keys() != {"title", "premise"}
        or not text(new["title"], 30)
        or not text(new["premise"], 300)
    ):
        raise ValueError("新连载须有最多 30 字的名字和最多 300 字的设定。")


def check_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"s[1-9][0-9]*", value):
        raise ValueError("连载编号无效。")


def check_options(options):
    if not isinstance(options, dict) or options.keys() - {
        "new",
        "id",
        "synopsis",
        "finale",
        "arc_end",
    }:
        raise ValueError("连载参数无效。")
    if not text(options.get("synopsis"), 200) or not isinstance(options.get("finale", False), bool):
        raise ValueError("需要最多 200 字的本话梗概，finale 须为布尔值。")
    if ("new" in options) == ("id" in options):
        raise ValueError("请指定新连载设定或已有连载编号。")
    if "arc_end" in options and ("new" in options or type(options["arc_end"]) is not bool):
        raise ValueError("arc_end 只能用于续画主线，须为布尔值。")
    if "new" in options:
        check_premise(options["new"])
    else:
        check_id(options["id"])


def check_outline(outline):
    if not isinstance(outline, list) or not 1 <= len(outline) <= 12:
        raise ValueError("卷纲须有 1–12 卷。")
    for arc in outline:
        if (
            not isinstance(arc, dict)
            or arc.keys() - {"title", "summary", "episodes"}
            or not text(arc.get("title"), 30)
            or not text(arc.get("summary"), 300)
        ):
            raise ValueError("每卷须有最多 30 字的卷名和最多 300 字的大纲。")
        if "episodes" in arc and (
            type(arc["episodes"]) is not int or not 1 <= arc["episodes"] <= 20
        ):
            raise ValueError("每卷计划话数须为 1–20 的整数。")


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


def initial_origin(where):
    if not text(where, 128) or re.search(r"\s", where) or where.startswith("feed:"):
        raise ValueError("归属须为 feed 或最多 128 字且不含空白的会话编号，不能以 feed: 开头。")
    return {"where": where, "kind": "动态" if where == "feed" else "未开始"}


def belongs_to(stored, conversation):
    if "where" not in stored:
        return stored == origin(conversation)
    if stored["where"] == "feed":
        return (
            conversation.kind == "group"
            and bool(conversation.channel_id)
            and conversation.conversation_id == "feed:" + conversation.channel_id
        )
    return stored["where"] == conversation.conversation_id


def same_place(first, second):
    if "where" not in first and "where" not in second:
        return first == second
    if "where" not in first:
        first, second = second, first
    if first["where"] == "feed":
        return second["kind"] == "动态"
    return first["where"] == second.get("where", second.get("conversation_id"))


def main_block(row, level):
    index = row["arc"]
    outline = row["outline"]
    arc = outline[index - 1]
    episodes = row["episodes"]
    drawn = sum(ep.get("arc") == index for ep in episodes)
    plan = f"（计划约 {arc['episodes']} 话）" if "episodes" in arc else ""
    heading = (
        f"主线《{row['title']}》（{row['id']}）：第 {index}/{len(outline)} 卷「{arc['title']}」，"
        f"本卷已画 {drawn} 话{plan}。共 {len(episodes)} 话。"
    )
    if level >= 6:
        return heading
    limit = 120 if level >= 2 else None
    lines = [heading, "基本设定：" + row["premise"][:limit], "本卷大纲：" + arc["summary"][:limit]]
    if index < len(outline):
        lines.append(f"下一卷：「{outline[index]['title']}」")
    if episodes and level < 3:
        recent = episodes[-1:] if level else episodes[-3:]
        lines.append("最近几话：" + " / ".join(e["synopsis"][:60] for e in recent))
    lines.append(
        "卷纲是你心里的创作计划：照着推进，可以即兴发挥细节；不要在漫画和文字里提前说出后面几卷的剧情。本卷差不多讲完时，在这一话加 arc_end。"
    )
    return "\n".join(lines)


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
            raise ValueError("连载中已满，请先完结或暂停一部，或者画独立短篇。")

    async def check_main(self, row):
        if not row.get("outline") or row["status"] == "finished":
            return
        for other in await self.rows():
            if (
                other["id"] != row["id"]
                and other.get("outline")
                and other["status"] != "finished"
                and same_place(row["origin"], other["origin"])
            ):
                raise ValueError("这里已有连载中或暂停的主线。")

    async def new_row(self, premise, owner):
        await self.check_capacity()
        keys = await self.ctx.storage.keys("series.")
        ids = {k.removeprefix("series.") for k in keys} | self.reservations.keys()
        number = max((int(series_id[1:]) for series_id in ids), default=0) + 1
        return {
            **premise,
            "id": f"s{number}",
            "origin": owner,
            "characters": [],
            "episodes": [],
            "status": "active",
            "arc": 1,
        }

    async def create(self, data):
        if not isinstance(data, dict) or data.keys() - {"title", "premise", "outline", "where"}:
            raise ValueError("连载参数无效。")
        premise = {"title": data.get("title"), "premise": data.get("premise")}
        check_premise(premise)
        row = await self.new_row(premise, initial_origin(data.get("where")))
        if "outline" in data:
            check_outline(data["outline"])
            row["outline"] = data["outline"]
            await self.check_main(row)
        await self.ctx.storage.set("series." + row["id"], row)
        return row["id"]

    async def reserve(self, options, conversation):
        owner = origin(conversation)
        if "new" in options:
            row = await self.new_row(options["new"], owner)
        else:
            series_id = options["id"]
            pending = self.reservations.get(series_id)
            row = await self.ctx.storage.get("series." + series_id)
            if (
                not row
                or not belongs_to(row["origin"], conversation)
                or row["status"] == "finished"
            ):
                raise ValueError("当前会话没有可以用这个编号续画的连载。")
            if pending:
                raise ValueError("这部连载正在画。")
            if "arc_end" in options and not row.get("outline"):
                raise ValueError("只有主线可以用 arc_end 结束本卷。")
            if row["status"] == "paused":
                await self.check_capacity()
            # Keep the resolved origin in memory until every page succeeds.
            row["origin"] = owner
        self.reservations[row["id"]] = Reservation(row)
        return row

    def release(self, series_id):
        self.reservations.pop(series_id)

    async def finish(self, series_id, story, cast, last_page):
        pending = self.reservations[series_id]
        row = await self.ctx.storage.get("series." + series_id) or pending.row
        row["origin"] = pending.row["origin"]
        row["characters"] = list(dict.fromkeys([*row["characters"], *cast]))
        arc = row.get("arc", 1)
        arc_end = story["series"].get("arc_end", False)
        if story["series"].get("finale") or (arc_end and arc == len(row["outline"])):
            row["status"] = "finished"
        elif not pending.status_set:
            row["status"] = "active"
        if arc_end and arc < len(row["outline"]):
            row["arc"] = arc + 1
        row["episodes"].append(
            {
                "number": len(row["episodes"]) + 1,
                "date": self.ctx.clock.now().astimezone(self.ctx.clock.local_tz).date().isoformat(),
                "title": story["title"],
                "synopsis": story["series"]["synopsis"],
                "last_page": last_page.model_dump(mode="json") if last_page else None,
                **({"arc": arc} if row.get("outline") else {}),
            }
        )
        await self.ctx.storage.set("series." + series_id, row)
        return len(row["episodes"])

    async def update(self, data):
        if (
            not isinstance(data, dict)
            or not data.keys() - {"id"}
            or data.keys() - {"id", "status", "arc", "outline", "where"}
        ):
            raise ValueError("请指定要修改的连载字段。")
        series_id = data.get("id")
        check_id(series_id)
        row = await self.ctx.storage.get("series." + series_id)
        if not row or data.get("status", row["status"]) not in ("active", "paused", "finished"):
            raise ValueError("连载编号或状态无效。")
        pending = self.reservations.get(series_id)
        if pending and data.keys() & {"where", "arc", "outline"}:
            raise ValueError("这部连载正在画，请画完后再改归属或卷纲。")
        if "where" in data:
            if row["episodes"]:
                raise ValueError("已画过的连载不能改归属。")
            row["origin"] = initial_origin(data["where"])
        if "outline" in data:
            check_outline(data["outline"])
            if len(data["outline"]) < row.get("arc", 1):
                raise ValueError("新卷纲短于当前卷。")
            row["outline"] = data["outline"]
            row.setdefault("arc", 1)
        if "arc" in data:
            arc = data["arc"]
            if type(arc) is not int or not 1 <= arc <= len(row.get("outline", [])):
                raise ValueError("请指定卷纲中的卷号。")
            row["arc"] = arc
        if data.get("status") == "active" and row["status"] != "active":
            await self.check_capacity(series_id)
        if "status" in data:
            row["status"] = data["status"]
        await self.check_main(row)
        await self.ctx.storage.set("series." + series_id, row)
        if pending:
            pending.status_set = True
