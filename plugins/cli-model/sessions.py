"""Connection-local history. Only digests and lengths survive a request."""

import asyncio
import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from .app_server import valid_path
from .protocol import dump
from .runner import CheckFailed


def digest(data):
    return hashlib.sha256(dump(data).encode()).hexdigest()


def overlap(old, new):
    # Test the longest suffix first, including when identical messages recur.
    for n in range(min(len(old), len(new)), 0, -1):
        if old[-n:] == new[:n]:
            return n
    return 0


@dataclass
class Row:
    text: str
    images: list = field(default_factory=list)

    def item(self):
        return dict(
            type="message",
            role="user",
            content=[
                *(dict(type="input_image", image_url=url) for url in self.images),
                dict(type="input_text", text=self.text),
            ],
        )


class Prompt:
    def __init__(self, req, model, effort, instructions, rows, names):
        session = req.session
        self.key = digest(session.key)
        self.epoch = digest(session.epoch)
        self.trace = digest(req.trace_id)
        self.model = model
        self.instructions = instructions
        self.rows = rows
        self.messages = req.messages
        self.start = session.stable_count
        self.head = session.head_count
        self.tools = (
            "\n".join(["[工具说明]", *(dump(t.model_dump(mode="json")) for t in req.tools)])
            if req.tools
            else ""
        )
        self.hint = (
            "按输出格式给出下一步：回复，或者调用这些工具 " + dump(names) if req.tools else ""
        )
        # Per-request choices live in outputSchema. Tool continuations can
        # retain this input, so it must not carry a stale eligibility list.
        self.hashes = [
            digest([m.model_dump(mode="json", exclude={"cache_breakpoint"}), row.text, row.images])
            for m, row in zip(req.messages, rows, strict=True)
        ]
        self.config = digest([model, effort, instructions, self.tools, self.hashes[: self.head]])
        self.history = [
            (h, len(row.text))
            for h, row in zip(
                self.hashes[self.head : self.start], rows[self.head : self.start], strict=True
            )
        ]

    def payload(self, offset):
        rows = self.rows[offset:]
        text = [r.text for r in rows]
        if self.hint:
            text.append(self.hint)
        return "\n".join(text), [url for r in rows for url in r.images]

    def continuation(self, slot):
        n = len(slot.previous)
        if (
            not slot.calls
            or slot.trace != self.trace
            or self.hashes[:n] != slot.previous
            or len(self.rows) <= n
        ):
            return False
        msg = self.messages[n]
        if msg.role != "assistant" or msg.parts or calls_digest(msg.tool_calls) != slot.calls:
            return False
        extra = self.messages[n + 1 :]
        ids = [m.tool_call_id for m in extra if m.role == "tool"]
        return ids == [c.call_id for c in msg.tool_calls] and all(
            m.role != "assistant" for m in extra
        )


def calls_digest(calls):
    return digest([c.model_dump(mode="json") for c in calls]) if calls else None


@dataclass
class Slot:
    key: str
    epoch: str
    config: str
    history: list = field(default_factory=list)
    first: str | None = None
    latest: str | None = None
    trace: str | None = None
    previous: list = field(default_factory=list)
    calls: str | None = None
    offset: int = 0
    idle_since: float | None = None
    timer: asyncio.Task | None = None

    def remember(self, prompt, turn_id, answer):
        self.first = self.first or turn_id
        self.latest = turn_id
        self.trace = prompt.trace
        self.previous = prompt.hashes
        self.calls = calls_digest(answer.tool_calls)

    def compare(self, prompt, limits):
        if self.epoch != prompt.epoch:
            return "epoch", 0
        if self.config != prompt.config:
            return "config", 0
        n = overlap(self.history, prompt.history)
        if self.history and not n:
            return "mismatch", 0
        current = len(prompt.instructions) + sum(size for _, size in prompt.history)
        projected = current + sum(size for _, size in self.history[: len(self.history) - n])
        if projected > min(current * limits["session_cap_ratio"], limits["session_max_chars"]):
            return "cap", 0
        return None, n


@dataclass
class SessionHandoff:
    """A single generate call owns its slot until it returns the answer."""

    pending: tuple["Sessions", str, Slot] | None = None

    async def finish(self, result):
        if self.pending is None:
            return
        sessions, key, slot = self.pending
        if (
            sessions.conn.dead
            or sessions.service.connection is not sessions.conn
            or sessions.slots.get(key) is not slot
        ):
            return
        if result is not None and result.finish in ("stop", "tool_calls"):
            sessions.release(key, slot)
        else:
            await sessions.discard(key, "error")


class Sessions:
    def __init__(self, service, conn):
        self.service = service
        self.conn = conn
        self.clock = service.clock
        self.limits = service.profile
        self.lock = asyncio.Lock()
        self.slots = {}
        self.reasons = {}

    async def stop(self):
        timers = [s.timer for s in self.slots.values() if s.timer]
        for task in timers:
            task.cancel()
        await asyncio.gather(*timers, return_exceptions=True)
        self.slots.clear()
        self.reasons.clear()

    async def discard(self, key, reason):
        slot = self.slots.pop(key, None)
        if reason:
            self.reasons[key] = reason
            if len(self.reasons) > self.limits["max_sessions"]:
                self.reasons.pop(next(iter(self.reasons)))
        if slot:
            if slot.timer and slot.timer is not asyncio.current_task():
                slot.timer.cancel()
            await self.service.drop(self.conn, slot.key)

    async def preparation_failed(self, session, stats):
        key = digest(session.key)
        async with self.lock:
            slot = self.slots.get(key)
            if slot and slot.idle_since is not None:
                stats["session"] = "continued"
                await self.discard(key, "error")

    async def expire(self, key, slot):
        remaining = (
            slot.idle_since + self.limits["session_idle_minutes"] * 60 - self.clock.monotonic()
        )
        await self.clock.sleep(max(0, remaining))
        async with self.lock:
            if self.slots.get(key) is slot and slot.timer is asyncio.current_task():
                await self.discard(key, "idle")

    async def reserve(self, prompt, stats):
        key = prompt.key
        slot = self.slots.get(key)
        n = 0
        if slot:
            if slot.idle_since is None:
                raise CheckFailed("busy")
            if slot.timer:
                slot.timer.cancel()
                slot.timer = None
            if self.clock.monotonic() - slot.idle_since >= self.limits["session_idle_minutes"] * 60:
                reason = "idle"
            else:
                reason, n = slot.compare(prompt, self.limits)
            if reason:
                await self.discard(key, reason)
                slot = None
        if slot:
            stats["session"] = "continued"
        else:
            if len(self.slots) >= self.limits["max_sessions"]:
                idle = [k for k, v in self.slots.items() if v.idle_since is not None]
                if not idle:
                    raise CheckFailed("busy")
                oldest = min(idle, key=lambda k: self.slots[k].idle_since)
                await self.discard(oldest, "cap")
            reason = self.reasons.pop(key, None)
            stats["session"] = "rebuilt" if reason else "new"
            if reason:
                stats["session_reason"] = reason
            try:
                thread = await self.service.thread(self.conn, prompt.model, prompt.instructions)
            except BaseException:
                await self.discard(key, "error")
                raise
            slot = self.slots[key] = Slot(thread, prompt.epoch, prompt.config)
        slot.idle_since = None
        return slot, n

    async def prepare(self, slot, prompt, n, new):
        if not new and prompt.continuation(slot):
            slot.offset = len(slot.previous) + 1
            return
        if slot.first:
            result = await self.conn.rpc(
                "thread/revert", threadId=slot.key, beforeTurnId=slot.first
            )
            thread = result["thread"]
            if thread["id"] != slot.key or not valid_path(thread.get("path")):
                raise ValueError
            slot.first = None
        rows = prompt.rows[prompt.head + n : prompt.start]
        if new and prompt.tools:
            rows = [Row(prompt.tools), *rows]
        if rows:
            await self.conn.rpc(
                "thread/inject_items", threadId=slot.key, items=[r.item() for r in rows]
            )
        slot.history.extend(prompt.history[n:])
        slot.offset = prompt.start

    def release(self, key, slot):
        slot.idle_since = self.clock.monotonic()
        if not self.service.checking and not self.conn.dead:
            slot.timer = asyncio.create_task(self.expire(key, slot))

    @asynccontextmanager
    async def use(self, prompt, stats, handoff=None):
        async with self.lock:
            slot, n = await self.reserve(prompt, stats)
        try:
            await self.prepare(slot, prompt, n, stats["session"] != "continued")
            yield slot
        except BaseException:
            await self.discard(prompt.key, "error")
            raise
        else:
            if handoff is None:
                self.release(prompt.key, slot)
            else:
                handoff.pending = self, prompt.key, slot
