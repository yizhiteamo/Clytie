"""已发布动态的群交付。等待仅属于当前进程。"""

import asyncio
from datetime import datetime, time, timedelta
from functools import partial

from clytie.backup.coordination import run_sync
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.events import background
from clytie.plugin_host.support import timed
from clytie.sdk import CancelToken
from clytie.sdk.types import Conversation, TextPart

from .context import message
from .delivery_parts import asset_part_groups
from .feed import audit

# 平台提供的错误字段可以是任意文字。审计只接收本体识别的原因。
DELIVERY_REASONS = {
    "test_only",
    "not_admitted",
    "not_registered",
    "owner_absent",
    "membership_unknown",
    "paused",
    "shutdown_before_send",
    "silenced",
    "asset_rejected",
    "group_timeout",
    "auth_invalid",
    "quota_exhausted",
    "rate_limited",
    "transient",
    "cancelled_before_send",
}


class FeedShares:
    def __init__(self, agent):
        self.agent = agent
        self.workers = set()
        self.stopping = asyncio.Event()
        self.group_locks = {}

    async def schedule(self, post, products, comic_invocations):
        config = self.agent.config["feed"]
        targets = config.get("share_to")
        if not targets:
            return
        if post.visibility != "public":
            for cid in dict.fromkeys(targets):
                await self.agent.kernel.persist(
                    post.trace_id,
                    partial(audit, self.agent.ledger),
                    post.trace_id,
                    "feed.share.skipped",
                    conversation_id=cid,
                    feed_intent_id=post.intent_id,
                    reason="share_not_public",
                )
            return
        # Products and published images have the same order. Only the published prefix counts.
        batches = {}
        for key, part in zip(products, post.parts[1:]):
            batches.setdefault(key[0], []).append(part.asset)
        if config.get("share", "comics") == "comics" and comic_invocations.isdisjoint(batches):
            return
        deadline = self.agent.clock.monotonic() + 30 * 60
        for cid in dict.fromkeys(targets):
            task = background(self._share(post, batches.values(), cid, deadline))
            self.workers.add(task)
            task.add_done_callback(self._finished)

    def _finished(self, task):
        self.workers.discard(task)
        if not task.cancelled() and task.exception():
            self.agent.log.warning("feed.share.failed")

    async def drain(self):
        if self.workers:
            await asyncio.gather(*tuple(self.workers))

    def _target(self, cid):
        target = self.agent.admission.conversations.get(cid, {})
        if target.get("kind") != "group":
            return None
        account = next(
            (
                c["account"]
                for c in self.agent.config["channels"]
                if c["plugin"] == target["channel"]
            ),
            None,
        )
        if account is None or account not in self.agent.kernel.delivery.channels:
            return None
        return Conversation(
            conversation_id=cid, channel_id=account, kind="group", scene=target["scene"]
        )

    async def _reason(self, target, *, fresh=False):
        agent = self.agent
        if target is None:
            return "not_registered"
        if (await agent.proactive_pause.status())["paused"]:
            return "paused"
        mode = agent.admission.mode
        reason = await agent.admission.share_reason(target, fresh=fresh)
        if reason:
            return reason
        if agent.shutting_down or self.stopping.is_set() or agent.kernel.delivery.session_ending:
            return "shutdown_before_send"
        if agent.kernel.delivery.silenced:
            return "silenced"
        if agent.admission.mode != mode:
            return "not_admitted"
        return agent.admission.reason(target, None)

    async def delivery_reason(self, intent):
        target = self._target(intent.conversation_id)
        if target is None or target.channel_id != intent.channel_id:
            return "not_registered"
        return await self._reason(target, fresh=True)

    def _recent(self, target):
        since = self.agent.clock.now() - timedelta(minutes=2)
        return (
            self.agent.ledger.db.execute(
                """SELECT 1 FROM inbound WHERE json_extract(data,'$.conversation_id')=?
               AND json_extract(data,'$.channel_id')=?
               AND json_extract(data,'$.type')='conversation.message'
               AND julianday(CASE WHEN json_extract(data,'$.historical') THEN
                   json_extract(data,'$.message.sent_at') ELSE json_extract(data,'$.received_at') END)
                   > julianday(?) LIMIT 1""",
                (target.conversation_id, target.channel_id, since.isoformat()),
            ).fetchone()
            is not None
        )

    def _count_today(self, cid):
        clock = self.agent.clock
        start = datetime.combine(
            clock.now().astimezone(clock.local_tz).date(), time(), clock.local_tz
        )
        # Count the first (text) delivery once, including an uncertain receipt after restart.
        return self.agent.ledger.db.execute(
            """SELECT count(*) FROM record r JOIN intent i ON r.id=json_extract(i.data,'$.trace_id')
               JOIN attempt a ON i.id=json_extract(a.data,'$.intent_id')
               AND json_extract(a.data,'$.n')=json_extract(i.data,'$.attempts')
               WHERE json_extract(r.data,'$.feed_share_of') IS NOT NULL
               AND json_extract(r.data,'$.conversation_id')=?
               AND coalesce(json_extract(i.data,'$.split.index'),0)=0
               AND json_extract(i.data,'$.status') IN ('sent','unknown')
               AND julianday(coalesce(json_extract(a.data,'$.receipt.at'),json_extract(a.data,'$.started_at')))
               >= julianday(?) AND julianday(coalesce(json_extract(a.data,'$.receipt.at'),
               json_extract(a.data,'$.started_at'))) < julianday(?)""",
            (cid, start.isoformat(), (start + timedelta(days=1)).isoformat()),
        ).fetchone()[0]

    async def _content_or_limit_reason(self, post, target):
        agent = self.agent
        limit = agent.config["feed"].get("share_daily_limit")
        if (
            limit is not None
            and await run_sync(agent.ledger, self._count_today, target.conversation_id) >= limit
        ):
            return "daily_limit"
        if "privacy" in await agent.outbound.check(post.parts[0].text, target.scene):
            return "outbound_blocked"
        return None

    async def _lead(self, post, target, trace, finalization):
        agent = self.agent
        if agent.model_health == "auth_invalid":
            return "error", ""
        messages = [
            message("system", agent.persona.scene_text(target.scene)),
            message(
                "system",
                f"你刚发了一条动态，带 {len(post.parts) - 1} 张图，现在要分享到群里（{target.scene}）。"
                "只写一句不超过 30 字的开场白，像到群里自然地说一声。"
                "不要重复动态正文，不要编造正文里没有的内容。只返回这句话。",
            ),
            message("user", post.parts[0].text),
        ]
        try:
            turn = await agent._generate(
                trace,
                messages,
                [],
                target,
                CancelToken(),
                finalization,
                share_lead=True,
                deadline=agent.clock.now() + timedelta(seconds=20),
            )
        except (TimeoutError, asyncio.TimeoutError):
            return "timeout", ""
        except Exception:
            return "error", ""
        if turn.finish == "deadline":
            return "timeout", ""
        if turn.finish != "stop" or turn.tool_calls or turn.error:
            return "error", ""
        text, _ = await agent.clean_outbound_text(trace, turn.text or "", target.kind)
        text = text.strip()
        if not text:
            return "empty", ""
        if len(text) > 30:
            return "too_long", text
        if await agent.outbound.check(text, target.scene):
            return "blocked", text
        return "used", text

    async def _share(self, post, batches, cid, deadline):
        agent = self.agent

        async def note(kind, trace=post.trace_id, **fields):
            await run_sync(
                agent.ledger,
                partial(audit, agent.ledger),
                trace,
                "feed.share." + kind,
                conversation_id=cid,
                feed_intent_id=post.intent_id,
                **fields,
            )

        await note("scheduled")
        target = self._target(cid)
        while True:
            reason = await self._reason(target)
            if reason:
                await note("skipped", reason=reason)
                return
            remaining = deadline - agent.clock.monotonic()
            if remaining <= 0 or not await run_sync(agent.ledger, self._recent, target):
                break
            reason = await self._content_or_limit_reason(post, target)
            if reason:
                await note("skipped", reason=reason)
                return
            try:
                await timed(self.stopping.wait(), agent.clock, min(60, remaining))
            except TimeoutError:
                pass

        async with self.group_locks.setdefault(cid, asyncio.Lock()):
            # 同群的上一条分享可能还在生成开场白，排到后再查一次。
            reason = await self._content_or_limit_reason(post, target)
            if reason:
                await note("skipped", reason=reason)
                return
            finalization = OwnedFinalization(agent.kernel.delivery)
            try:
                record = await agent.kernel.open_record(
                    finalization=finalization,
                    conversation=target,
                    proactive=True,
                    feed_share_of=post.intent_id,
                )
                trace = record["trace_id"]
                agent._bind_finalization(trace, finalization)
                reason = await self._reason(target)
                if reason:
                    await agent.kernel.seal(trace, "cancelled")
                    await note("skipped", trace, reason=reason)
                    return
                result, lead = await self._lead(post, target, trace, finalization)
                await finalization.persist(
                    partial(audit, agent.ledger),
                    trace,
                    "feed.share.lead",
                    result=result,
                    chars=len(lead),
                )
                body = post.parts[0]
                if result == "used":
                    body = TextPart(text=f"{lead}\n\n{body.text}")
                features = agent.kernel.delivery.channels[target.channel_id].features()
                parts = [
                    [body],
                    *(group for batch in batches for group in asset_part_groups(batch, features)),
                ]
                intents = [
                    agent.intent(
                        record,
                        chunk,
                        kind="proactive",
                        split={"group_id": trace, "index": n, "total": len(parts)}
                        if len(parts) > 1
                        else None,
                    )
                    for n, chunk in enumerate(parts)
                ]
                outcomes = await agent.finish(trace, "ok", intents)
                for intent in intents:
                    status = outcomes.get(intent.intent_id)
                    if status != "sent":
                        row = await finalization.read(agent.ledger.get, "intent", intent.intent_id)
                        code = (row["error"] or {}).get("code")
                        await note(
                            "skipped",
                            trace,
                            reason=code if code in DELIVERY_REASONS else row["status"],
                        )
                        return
                await note("sent", trace)
            finally:
                finalization.release()
