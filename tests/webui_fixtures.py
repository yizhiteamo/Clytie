"""Handwritten works and local test pictures for the browser smoke test."""

from io import BytesIO

from PIL import Image, ImageDraw

from clytie.api.auth import APIError
from clytie.api.webui_assets import ImageResponse

PAGES = [digit * 64 for digit in "abcdef"]
MISSING = "0" * 64


def picture(asset_id):
    if asset_id == MISSING:
        raise APIError("not_found", 404)
    n = PAGES.index(asset_id)
    sky, hill, ink = [
        ("#e1e5d4", "#93a8b1", (54, 88, 117)),
        ("#f4dfc6", "#d9947d", "#8e4943"),
        ("#e1e9cf", "#9cb498", (56, 98, 87)),
    ][n % 3]
    image = Image.new("RGB", (400, 540), "#fff4de")
    pen = ImageDraw.Draw(image)
    pen.rectangle((10, 10, 390, 530), fill=sky, outline=ink, width=3)
    sun = 100 + 45 * n
    pen.ellipse((sun - 55, 65, sun + 55, 175), fill="#fff1be", outline="#d69a51", width=3)
    for x, y in [(45, 120), (200, 200), (160, 76)]:
        pen.rounded_rectangle((x, y, x + 112, y + 20), 10, fill="#fff9ea")
        pen.ellipse((x + 22, y - 26, x + 78, y + 17), fill="#fff9ea")
    pen.polygon(
        [(12, 370), (68, 265), (210, 355), (314, 245), (388, 303), (388, 528), (12, 528)], fill=hill
    )
    pen.polygon([(12, 422), (130, 378), (266, 416), (388, 338), (388, 528), (12, 528)], fill=ink)
    x = 110 + 32 * n
    pen.line(
        [(x, 235), (x, 422), (x - 12, 433), (x - 26, 427), (x - 26, 415)], fill="#4b3633", width=6
    )
    rim = (103, 56, 56)
    pen.pieslice((x - 96, 262, x + 96, 414), 180, 360, fill="#b3554c", outline=rim, width=4)
    pen.pieslice((x - 45, 262, x + 45, 414), 180, 360, fill="#f1bd70", outline=rim, width=3)
    for i in range(7):
        pen.line((46 + i * 46, 470 + i % 2 * 22, 69 + i * 46, 470 + i % 2 * 22), fill=sky, width=3)
    out = BytesIO()
    image.save(out, "PNG")
    return ImageResponse(out.getvalue(), "image/png")


def fictional_works(earlier):
    comics = []
    series = []
    cast = []
    for i, (title, name, character) in enumerate(
        [
            ("离家出走的雨伞", "下雨邮局", "阿伞"),
            ("山那边的来信", "云朵投递员", "小云"),
            ("春天借走了绿色", "窗台植物志", "嫩芽"),
        ]
    ):
        comics.append(
            dict(
                id=f"book-{i}",
                title=title,
                at=earlier(55 + i * 1440),
                images=PAGES[i : i + 3],
                meta=["3 页", f"用时 {i + 2} 分钟"],
                badges=["动态" if i == 0 else "私聊", "短篇" if i == 0 else name],
            )
        )
        series.append(
            dict(
                id=f"S-0{i + 1}",
                title=name,
                subtitle="连载中" if i < 2 else "已完结",
                text=[
                    "上一话，邮局接到了一封寄给雨天的信。",
                    "上一话，小云把第一封信送到了山的另一边。",
                    "上一话，窗台上的伙伴们为春天染好了最后一片叶子。",
                ][i],
                progress=dict(done=[5, 2, 8][i]),
            )
        )
        cast.append(
            dict(
                id=["umber", "cirrus", "sprout"][i],
                title=character,
                image=PAGES[i + 3],
                text=[
                    "雨天最开心，喜欢听雨水落在伞面上的声音。和小云是老搭档。",
                    "好奇心很重，经常顺着风去送信。住在阿伞家的屋顶上。",
                    "说话喜欢押韵，遇事先乐观再说。是窗台花店的老朋友。",
                ][i],
                chips=[name, "雨季" if i < 2 else "花店"],
                subtitle="所有会话" if i < 2 else "仅主人私聊",
            )
        )
    return {"comics": dict(items=comics), "series": dict(items=series), "cast": dict(items=cast)}


def posts(earlier):
    result = []
    for i, text in enumerate(
        [
            "今天的小剧场：一把雨伞决定离家出走，去看看晴天是什么样子。\n结局有点出乎它的意料。",
            "早上的阳光把桌上的水彩纸晒得暖暖的，适合画点什么。",
            "晚上读到一篇讲苔藓的文章，原来它们能在石头上住几百年。",
            "被拜托发一条：今天的云像一整片撕开的棉花糖。",
        ]
    ):
        count = int(i == 0)
        result.append(
            dict(
                at=earlier([35, 430, 1280, 3360][i]),
                text=text,
                visibility="public" if i != 2 else "friends",
                source="owner" if i == 3 else "self",
                status=["sent", "sent", "unknown", "deleted"][i],
                asset_ids=[PAGES[:3], PAGES[3:4], [], []][i],
                shares=dict(total=count, sent=count, failed=0, unknown=0, partial=0, pending=0),
            )
        )
    return result


def declarations(works, schedules):
    panels = []

    def add(plugin, key, kind, title, placement):
        panels.append(
            dict(
                plugin_id=plugin,
                id=key,
                kind=kind,
                title=title,
                placement=placement,
                data_route=f"/plugins/{plugin}/panels/{key}",
            )
        )

    if works:
        for key, title in [("comics", "漫画"), ("series", "连载"), ("cast", "角色表")]:
            add("fake-comics", key, "gallery" if key == "comics" else "cards", title, "works")
    if schedules:
        add("fake-diary", "schedule", "schedule", "今天的安排", "overview")
    return panels


def schedule():
    return dict(
        items=[
            dict(at="07:20", label="每日一报", state="done"),
            dict(at="11:30", label="想发就发", state="skipped"),
            dict(at="20:40", label="小剧场", state="planned"),
            dict(at="22:40", label="想发就发", state="planned"),
        ],
        bands=[dict(start="09:00", end="23:00", label="小剧场日 · 活跃时间")],
        quotas=[dict(label="动态", used=2, limit=5), dict(label="主动开口", used=1, limit=3)],
    )
