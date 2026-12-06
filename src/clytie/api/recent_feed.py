"""作品页的动态投影。只返回正文、配图编号和汇总的分享结果。"""

import json

from clytie.backup.coordination import run_sync


async def recent_feed(agent, limit=20):
    ledger = agent.ledger
    items = await run_sync(ledger, lambda: _items(ledger, limit))
    return {"configured": bool(agent.config.get("feed")), "items": items}


def _items(ledger, limit):
    rows = ledger.db.execute(
        """SELECT i.id, coalesce(json_extract(i.data,'$.feed_at'),
                                 json_extract(i.data,'$.created_at')) AS at,
                  json_extract(i.data,'$.status'), json_extract(i.data,'$.deleted_at'),
                  json_extract(i.data,'$.visibility'), json_extract(i.data,'$.parts'),
                  json_extract(r.data,'$.feed')
           FROM intent i JOIN record r ON r.id=json_extract(i.data,'$.trace_id')
           WHERE json_extract(i.data,'$.kind')='feed'
             AND json_extract(i.data,'$.delete_target') IS NULL
             AND json_extract(i.data,'$.status') IN ('sent','unknown','failed')
           ORDER BY at DESC, i.rowid DESC LIMIT ?""",
        (limit,),
    )
    posts = {}
    for key, at, status, deleted, visibility, raw, feed in rows:
        # 正文和配图超过保留期后，账本仍保留交付结果。
        parts = json.loads(raw) if raw else []
        posts[key] = dict(
            at=at,
            status="deleted" if deleted else status,
            visibility=visibility,
            source="self" if feed else "owner",
            text="".join(p["text"] for p in parts if p["type"] == "text"),
            asset_ids=[
                p["asset"]["asset_id"] for p in parts if p["type"] == "image" and p.get("asset")
            ],
            shares=dict(total=0, sent=0, failed=0, unknown=0, partial=0, pending=0),
        )
    if posts:
        # 一次群分享只有一条记录，正文和图片可能拆成多条交付意图。跳过未交付的记录。
        for key, status, count in ledger.db.execute(
            """SELECT json_extract(data,'$.feed_share_of'), json_extract(data,'$.delivery_status'),
                      count(*) FROM record
               WHERE json_extract(data,'$.feed_share_of') IN (SELECT value FROM json_each(?))
               AND json_extract(data,'$.delivery_status') IN ('sent','failed','unknown','partial','pending')
               GROUP BY 1, 2""",
            (json.dumps(list(posts)),),
        ):
            shares = posts[key]["shares"]
            shares["total"] += count
            shares[status] = count
    return list(posts.values())
