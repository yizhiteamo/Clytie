"""动态在账本中的交付意图和按受众筛选的只读摘要。"""

import json
from datetime import datetime
from typing import Literal

from clytie.sdk.types import Conversation, DeliveryIntent, FeedVisibility

FEED_PREFIX = "feed:"


def feed_conversation(account, scene):
    return Conversation(
        conversation_id=FEED_PREFIX + account, channel_id=account, kind="group", scene=scene
    )


class FeedIntent(DeliveryIntent):
    kind: Literal["feed"] = "feed"
    conversation_id: None = None
    visibility: FeedVisibility
    context_images: bool = False
    # 删除意图指向本地原意图和平台收据，不复制正文。
    delete_target: str | None = None
    post_id: str | None = None


def recent_feed(ledger, *, owner_private, explanation=""):
    rows = ledger.db.execute(
        """SELECT data FROM intent WHERE json_extract(data,'$.kind')='feed'
           AND json_extract(data,'$.status')='sent'
           AND json_extract(data,'$.delete_target') IS NULL
           AND (? OR json_extract(data,'$.visibility')='public')
           ORDER BY json_extract(data,'$.feed_at') DESC, rowid DESC LIMIT 5""",
        (owner_private,),
    )
    entries = []
    refs = {}
    for number, (raw,) in enumerate(rows, 1):
        row = json.loads(raw)
        parts = row.get("parts") or []
        text = "".join(p["text"] for p in parts if p["type"] == "text")[:60]
        count = row.get("feed_image_count", 0)
        instant = datetime.fromisoformat(row["feed_at"]).astimezone(ledger.clock.local_tz)
        state = "已删除" if row.get("deleted_at") else "已发"
        prefix = f"#{number} {instant:%Y-%m-%d %H:%M} {count}张图 {state} "
        entries.append((prefix, text))
        refs[number] = row["intent_id"]
    lines = ["最近的动态"]
    if explanation:
        lines.append(explanation)
    room = 400 - len("\n".join(lines)) - sum(len(prefix) + 1 for prefix, _ in entries)
    for index, (prefix, text) in enumerate(entries):
        excerpt = text[: room // (len(entries) - index)]
        room -= len(excerpt)
        lines.append(prefix + excerpt)
    return "\n".join(lines), refs
