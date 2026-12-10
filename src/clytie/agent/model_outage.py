"""模型断网只借真实回复尝试恢复。账本保存认领关系，计时器属于当前伴侣进程。"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from clytie.backup.coordination import run_sync
from clytie.kernel.events import background
from clytie.sdk.types import EventEnvelope

from .catch_up import CatchUpNote, HeldConversation, addressed_selection


class ModelUnreachable(RuntimeError):
    @staticmethod
    def matches(turn):
        return (
            turn.finish == "error"
            and turn.error
            and turn.error.code in {"transient", "rate_limited"}
        )


@dataclass
class Outage:
    start: datetime
    failures: int = 0
    notices: int = 0
    notified: set = field(default_factory=set)


@dataclass
class Pending:
    trace: str
    event: EventEnvelope
    created: datetime
    notice: bool


async def wait_first(*awaitables):
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ModelOutage:
    def __init__(self, agent):
        self.agent = agent
        self.current = None
        self.pending = set()
        self.worker = None
        self.wake = asyncio.Event()
        self.stopping = asyncio.Event()
        self.interval = 0
        self.refresh_lock = asyncio.Lock()

    @property
    def config(self):
        return self.agent.config.get("model_outage", {})

    @property
    def enabled(self):
        return self.config.get("enabled", True)

    @property
    def re_reply(self):
        return self.enabled and self.config.get("re_reply", True)

    def status(self):
        if self.current:
            return {"started_at": self.current.start.isoformat(), "pending": len(self.pending)}
        return None

    def delays(self):
        total = 0
        for delay in self.config.get("retry_backoff_seconds", (5, 15)):
            total += delay
            if total > self.config.get("retry_window_seconds", 60):
                break
            yield delay

    async def wait_retry(self, delay, limit, token):
        until = self.agent.clock.now() + timedelta(seconds=delay)
        if until >= limit:
            return False
        await wait_first(self.agent.clock.sleep_until(until), token.wait())
        token.raise_if_cancelled()
        return self.agent.clock.now() < limit

    def _begin(self):
        if self.current is None:
            self.current = Outage(self.agent.clock.now())
            self.interval = 0
            self.record("model_outage.started", started_at=self.current.start.isoformat())
        return self.current

    def record(self, kind, **fields):
        self.agent.log.info(kind, **fields)
        self.agent.track(self.agent.kernel.delivery.persist(self.audit, kind, **fields))

    def audit(self, kind, **fields):
        with self.agent.ledger.transaction():
            self.agent.ledger.audit(kind, **fields)

    def audit_result(self, trace, conversation_kind, count):
        row = self.agent.ledger.get("record", trace)
        self.audit(
            "model_outage.re_reply",
            trace_id=trace,
            conversation_kind=conversation_kind,
            count=count,
            result=(row["error"] or {}).get("code") or row["exec_status"],
        )

    async def can_promise(self, trace, events):
        if not self.re_reply or not events:
            return False

        def eligible():
            record = self.agent.ledger.get("record", trace)
            age = self.agent.clock.now() - datetime.fromisoformat(record["created_at"])
            if age >= timedelta(hours=self.config.get("private_hours", 24)):
                return False
            return not self.agent.ledger.db.execute(
                "SELECT 1 FROM invocation WHERE json_extract(data,'$.trace_id')=? LIMIT 1", (trace,)
            ).fetchone()

        return (
            not self.agent.boundary.paused(events[-1].message.sender)
            and await self.agent.admission.accept_checked(events[-1])
            and await self.agent.kernel.persist(trace, eligible)
        )

    def claimed(self, batch):
        note = batch.get("catch_up")
        if note and note.outage_minutes is not None:
            self.pending.difference_update(note.historical)
            if not self.pending:
                self.wake.set()

    def failed(self, code="model_unreachable"):
        state = self._begin() if code == "model_unreachable" else self.current
        if state:
            state.failures += 1
        return state

    def model_succeeded(self):
        state = self.current
        if state is None:
            return
        self.current = None
        self.record(
            "model_outage.ended",
            started_at=state.start.isoformat(),
            duration_seconds=int((self.agent.clock.now() - state.start).total_seconds()),
            failed_replies=state.failures,
            notices=state.notices,
        )
        self.wake.set()
        self.schedule()

    def _project(self, value):
        if not (value.get("message") or {}).get("parts"):
            return None
        event = self.agent.conversation_messages.mark(
            EventEnvelope.model_validate(
                {k: value[k] for k in EventEnvelope.model_fields if k in value}
            )
        )
        if event.conversation.kind == "group" and not (
            event.addressed.mention or event.addressed.name or event.addressed.reply_to_self
        ):
            return None
        return event

    def _inputs(self):
        values = self.agent.ledger.outage_reply_inputs(
            self.agent.clock.now(),
            self.config.get("private_hours", 24),
            self.config.get("group_hours", 24),
            project=self._project,
        )
        return [
            Pending(trace, event, datetime.fromisoformat(created), notice)
            for trace, event, created, notice in values
        ]

    async def refresh(self):
        async with self.refresh_lock:
            inputs = []
            if self.re_reply:
                for item in await run_sync(self.agent.ledger, self._inputs):
                    if not self.agent.boundary.filtered(
                        item.event
                    ) and await self.agent.admission.accept_checked(item.event):
                        inputs.append(item)
            self.pending = {item.event.event_id for item in inputs}
            if not inputs:
                self.wake.set()
            return inputs

    async def restore(self):
        if await self.refresh():
            self._begin()
            self.schedule()

    def schedule(self):
        if (
            self.pending
            and not self.stopping.is_set()
            and (self.worker is None or self.worker.done())
        ):
            self.worker = background(self._work())

    def stop(self):
        self.stopping.set()
        self.wake.set()

    async def after_failure(self):
        await self.refresh()
        self.schedule()

    def note(self, items):
        age = self.agent.clock.now() - min(item.created for item in items)
        return CatchUpNote(
            {i.event.event_id for i in items},
            (),
            0,
            "",
            retry=True,
            outage_minutes=max(0, int(age.total_seconds() // 60)),
            outage_notice=any(item.notice for item in items),
        )

    @property
    def settings(self):
        config = self.agent.config.get("catch_up", {})
        return {
            k: config.get(k, v)
            for k, v in (
                ("group_people_max", 3),
                ("group_addressed_max", 10),
                ("group_context_before", 5),
                ("group_stale_minutes", 60),
            )
        }

    async def select(self, items):
        items.sort(key=lambda item: item.event.message.sent_at)
        if not items or items[0].event.conversation.kind == "private":
            return items
        settings = self.settings
        ids = addressed_selection(
            [i.event for i in items], settings["group_people_max"], settings["group_addressed_max"]
        )
        selected = [i for i in items if i.event.event_id in ids]
        omitted = {i.trace for i in items} - {i.trace for i in selected}
        if omitted:
            await run_sync(
                self.agent.ledger, self.agent.ledger.skip_catch_up, [], list(omitted), outage=True
            )
        return selected

    async def merge_live(self, batch):
        event = batch["events"][-1]
        if (
            not self.pending
            or not self.re_reply
            or event.message.sender.role != "owner"
            or batch.get("reaction")
            or batch.get("recovery")
            or self.agent._inbound_blocked()
        ):
            return
        items = await self.select(
            [i for i in await self.refresh() if i.event.conversation == event.conversation]
        )
        items = [
            i for i in items if i.event.message.sender.actor_id == event.message.sender.actor_id
        ]
        if not items:
            return
        held = HeldConversation(self.agent, event.conversation.kind == "private")
        history = [i.event for i in items]
        sources = {i.event.event_id: i.trace for i in items}
        if not await held.should_respond(
            dict(
                events=history,
                finalizations=batch["finalizations"],
                retry_sources=sources,
                catch_up=self.note(items),
                stale_minutes=self.settings["group_stale_minutes"],
            )
        ):
            return
        await self.agent.prewrites.discard(batch, "batch_changed")
        note = self.note(items)
        batch["catch_up"] = batch["catch_up"].combined(note) if batch.get("catch_up") else note
        batch["events"][:0] = history
        batch.setdefault("retry_sources", {}).update(sources)

    async def revalidate(self, batch):
        """注意力等待期间，原记录可能已到期或被同会话的实时回复认领。"""
        note = batch.get("catch_up")
        if not note or note.outage_minutes is None:
            return
        sources = batch["retry_sources"]
        current = {item.event.event_id: item for item in await self.refresh()}
        kept = [
            current[key]
            for key, trace in sources.items()
            if key in current and current[key].trace == trace
        ]
        valid = {item.event.event_id for item in kept}
        batch["events"] = [
            event
            for event in batch["events"]
            if event.event_id not in sources or event.event_id in valid
        ]
        batch["retry_sources"] = {item.event.event_id: item.trace for item in kept}
        batch["catch_up"] = self.note(kept) if kept else None
        if len(kept) != len(sources):
            await self.agent.prewrites.discard(batch, "batch_changed")

    async def _work(self):
        try:
            while self.pending and not self.stopping.is_set():
                self.wake.clear()
                if self.current:
                    delays = self.config.get("recheck_minutes", (1, 2, 4, 8, 15))
                    delay = delays[min(self.interval, len(delays) - 1)]
                    await wait_first(self.agent.clock.sleep(delay * 60), self.wake.wait())
                if self.stopping.is_set():
                    break
                items = await self.refresh()
                if not items:
                    break
                attempted = await self.attempt(items)
                if attempted and self.current:
                    self.interval += 1
                await self.refresh()
                if (
                    self.pending
                    and not self.current
                    and self.pending == {i.event.event_id for i in items}
                ):
                    await wait_first(self.agent.clock.sleep(60), self.stopping.wait())
        except Exception as exc:
            self.agent.log.warning("model_outage.recovery_failed", error_type=type(exc).__name__)

    async def attempt(self, items):
        if self.agent._inbound_blocked():
            return False
        ready = []
        paused_groups = {}
        for item in items:
            event = item.event
            if self.agent.boundary.paused(event.message.sender):
                continue
            if event.conversation.kind == "group" and event.message.sender.role != "owner":
                cid = event.conversation.conversation_id
                if cid not in paused_groups:
                    paused_groups[cid] = await run_sync(
                        self.agent.ledger, self.agent.safety_belt.paused, cid
                    )
                if paused_groups[cid]:
                    continue
            ready.append(item)
        if not ready:
            return False

        def priority(item):
            event = item.event
            owner_private = (
                event.conversation.kind == "private"
                and event.message.sender.actor_id == self.agent.admission.owner
            )
            return (not owner_private, item.created)

        first = min(ready, key=priority)
        selected = await self.select(
            [i for i in ready if i.event.conversation == first.event.conversation]
        )
        if not selected:
            return False
        actor = min(selected, key=lambda i: i.created).event.message.sender.actor_id
        batch = [i for i in selected if i.event.message.sender.actor_id == actor]
        held = HeldConversation(self.agent, first.event.conversation.kind == "private")
        await held.stage_retries([(i.event, i.trace) for i in batch])
        await held.finish(self.settings, False, outage_note=self.note(batch))
        if held.finalization:
            complete = asyncio.Event()
            held.finalization.on_complete(complete.set)
            await wait_first(complete.wait(), self.stopping.wait())
            if held.joined_finalization:
                complete.clear()
                held.joined_finalization.on_complete(complete.set)
                await wait_first(complete.wait(), self.stopping.wait())
        return bool(held.retry_traces)
