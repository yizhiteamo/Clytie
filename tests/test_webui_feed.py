"""作品页只呈现动态内容和按群汇总的分享结果。"""

import json

from clytie.api.operations import companion_operation
from clytie.api.overview import live_overview
from clytie.api.recent_feed import recent_feed
from clytie.kernel.ledger import encode

from .test_agent import event
from .test_feed_agent import setup_agent as setup_agent
from .test_feed_agent import stop, submit
from .test_memory_agent import tool
from .test_storage_agent_lifecycle import ready_runtime
from .test_webui_overview import validate


async def recent(agent, **args):
    result = await recent_feed(agent, **args)
    validate("recent_feed", result)
    return result


async def test_feed_recent_reads_through_storage_owner_without_feed_configuration(tmp_path):
    async with ready_runtime(tmp_path) as runtime:
        result = await companion_operation(runtime, "feed/recent", {"limit": 20})
        validate("recent_feed", result)
        assert result == {"configured": False, "items": []}


async def test_feed_recent_follows_owner_deletion_and_self_share(setup_agent):
    agent, channel, model = await setup_agent(
        tool("core_post_feed", text="纸船"),
        stop("发好了"),
        tool("core_delete_feed", number=1),
        stop("删好了"),
        stop("纸灯"),
        stop("来看看"),
    )
    agent.config["feed"]["visibility"] = "friends"
    posted_at = agent.ledger.now()
    for _ in range(2):
        await agent.receive(event(agent, text="fictional-secret"))
        await agent.drain()
        agent.clock.advance(2)
    agent.config["feed"].update(share_to=["test_group"], share="all", visibility="public")
    await submit(agent)
    await agent.drain()
    before = (len(channel.posts), len(channel.sent), len(model.requests))
    result = await recent(agent)
    assert result["configured"]
    shared, deleted = result["items"]
    assert (shared["text"], shared["source"], shared["status"]) == ("纸灯", "self", "sent")
    assert shared["visibility"] == "public"
    assert shared["shares"] == dict(total=1, sent=1, failed=0, unknown=0, partial=0, pending=0)
    assert deleted == dict(
        at=posted_at,
        text="纸船",
        source="owner",
        visibility="friends",
        status="deleted",
        asset_ids=[],
        shares=dict(total=0, sent=0, failed=0, unknown=0, partial=0, pending=0),
    )
    assert (await recent(agent, limit=1))["items"] == [shared]
    del agent.config["feed"]
    assert await recent(agent) == {"configured": False, "items": [shared, deleted]}
    assert before == (len(channel.posts), len(channel.sent), len(model.requests))
    assert all(
        secret not in json.dumps(result)
        for secret in ("fake", "post_a", "test_group", "owner_private", "fictional-secret")
    )


async def test_feed_recent_limits_terminal_posts_and_projects_only_allowed_fields(setup_agent):
    agent, _, _ = await setup_agent()
    ledger = agent.ledger
    marker = "fictional-secret"
    with ledger.transaction():
        ledger.put("record", "source", dict(feed=True, channel_id=marker))
        for index, status in enumerate(["sent"] * 19 + ["unknown", "failed", "pending"]):
            row = dict(
                trace_id="source",
                kind="feed",
                status=status,
                visibility="self" if index == 19 else "public",
                created_at=ledger.now(),
                parts=None,
                post_id=marker,
                channel_id=marker,
            )
            if status in {"sent", "unknown"}:
                row["feed_at"] = ledger.now()
            if index == 18:
                row["parts"] = [
                    {"type": "text", "text": "折纸"},
                    *(
                        {"type": "image", "asset": {"asset_id": c * 64, "origin": marker}}
                        for c in "ba"
                    ),
                ]
            ledger.put("intent", f"post-{index}", row)
        for index, status in enumerate(["sent", "failed", "partial", "unknown", "pending", "none"]):
            ledger.put(
                "record",
                f"share-{index}",
                dict(
                    feed_share_of="post-18",
                    delivery_status=status,
                    conversation_id=f"{marker}-{index}",
                    display_name=marker,
                ),
            )
    result = await recent(agent)
    assert marker not in json.dumps(result)
    assert len(result["items"]) == 20
    failed, unknown, shared = result["items"][:3]
    assert failed["status"] == "failed" and failed["at"] == ledger.now()
    assert (unknown["status"], unknown["visibility"]) == ("unknown", "self")
    assert unknown["text"] == "" and unknown["asset_ids"] == []
    assert shared["text"] == "折纸" and shared["asset_ids"] == ["b" * 64, "a" * 64]
    assert shared["shares"] == dict(total=5, sent=1, failed=1, partial=1, unknown=1, pending=1)


async def test_last_reply_uses_latest_attempt_insertion_and_skips_unrelated_receipts(setup_agent):
    agent, _, _ = await setup_agent()
    ledger = agent.ledger

    def attempt(key, kind, status, receipt_status):
        at = ledger.now()
        receipt = dict(intent_id=key, status=receipt_status, at=at.replace("+00:00", "Z"))
        ledger.put("intent", key, dict(kind=kind, status=status))
        ledger.put("attempt", encode([key, 1]), dict(intent_id=key, receipt=receipt))

    with ledger.transaction():
        attempt("other", "proactive", "sent", "sent")
        attempt("uncertain", "reply", "unknown", "unknown")
    assert (await live_overview(agent))["last_reply_at"] is None

    with ledger.transaction():
        # 更晚写入的发送尝试，编号和平台时间都可能更小。
        latest = ledger.now()
        agent.clock.advance(1)
        attempt("z", "reply", "sent", "sent")
        attempt("a", "reply", "sent", "sent")
        row = ledger.get("attempt", encode(["a", 1]))
        row["receipt"]["at"] = latest.replace("+00:00", "Z")
        ledger.put("attempt", encode(["a", 1]), row)
        for index in range(120):
            attempt(f"skipped-{index}", "react", "sent", "sent")
        attempt("unknown", "reply", "unknown", "sent")
        attempt("failed", "reply", "sent", "failed")
    assert (await live_overview(agent))["last_reply_at"] == latest


async def test_last_reply_stops_at_match_before_old_attempts(setup_agent):
    from clytie.api.overview import _last_reply_at

    agent, _, _ = await setup_agent()
    ledger = agent.ledger
    with ledger.transaction():
        for index in range(4096):
            key = f"reply-{index}"
            receipt = dict(intent_id=key, status="sent", at=ledger.now())
            ledger.put("intent", key, dict(kind="reply", status="sent"))
            ledger.put("attempt", encode([key, 1]), dict(intent_id=key, receipt=receipt))
    # 只约束最新一条就能命中的样本。若又遍历所有旧尝试，SQLite 会中断查询。
    ledger.db.set_progress_handler(lambda: 1, 10_000)
    try:
        assert _last_reply_at(ledger) == ledger.now()
    finally:
        ledger.db.set_progress_handler(None, 0)
