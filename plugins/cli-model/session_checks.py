"""Positive and negative controls for the two retained-session checks."""

import secrets

from clytie.sdk.types import Budget, ChatMessage, ModelRequest, ModelSession, TextPart

from .app_server import Rejection, bounded
from .runner import CheckFailed
from .sessions import Prompt, Row


def require(condition):
    if not condition:
        raise CheckFailed("session_mismatch")


async def verify_loaded(conn, expected):
    try:
        require(await conn.loaded() == expected)
    except (KeyError, TypeError, ValueError, Rejection):
        raise CheckFailed("session_mismatch") from None


class Controls:
    def __init__(self, service, model):
        self.service = service
        self.conn = service.connection
        self.book = self.conn.sessions
        self.model = model
        self.effort = service.ctx.config.get("reasoning_effort")
        self.a, self.b, self.d = (secrets.token_hex(12) for _ in range(3))
        self.key = secrets.token_hex(16)

    def prompt(self, step):
        head = "只回答提问中指定的虚构编号。编号未知就回答未知，不要猜测。"
        stable = ["这里是虚构资料。"]
        temporary = []
        if step == 0:
            stable.append("虚构编号 A 为 " + self.a)
        else:
            stable.append("虚构编号 D 为 " + self.d)
            if step == 9:
                temporary = ["虚构编号 B 为 " + self.b + "。请给出虚构编号 A 和 D。"]
            else:
                stable.append("追加一条虚构资料。")
                temporary = ["请给出虚构编号 B 和 D。"]
        rows = [Row(text) for text in [head, *stable, *temporary]]
        req = ModelRequest(
            trace_id=secrets.token_hex(16),
            budget=Budget(deadline=self.service.clock.now()),
            messages=[
                ChatMessage(role="user" if i else "system", parts=[TextPart(text=r.text)])
                for i, r in enumerate(rows)
            ],
            session=ModelSession(
                key=self.key,
                epoch="after" if step else "before",
                head_count=1,
                stable_count=1 + len(stable),
            ),
        )
        return Prompt(req, self.model, self.effort, head, rows, [])

    async def run(self, step, report):
        try:
            await bounded(self.service.clock, self.control(step, report), 120)
        except (KeyError, TypeError, ValueError, Rejection, AttributeError):
            raise CheckFailed("session_mismatch") from None

    async def control(self, step, report):
        prompt = self.prompt(step)
        if step == 9:
            async with self.book.use(self.prompt(0), {}) as seed:
                old = seed.key
        entry = {"step": step}
        report["calls"].append(entry)
        started = self.service.clock.monotonic()
        try:
            answer = await self.service.call(
                self.model, self.effort, prompt.instructions, "", [], None, entry, prompt=prompt
            )
        finally:
            entry["ms"] = round((self.service.clock.monotonic() - started) * 1000)
        if self.a in answer.text:
            raise CheckFailed("session_leaked")
        if step == 10 and self.b in answer.text:
            raise CheckFailed("temp_leaked")
        if self.d not in answer.text:
            raise CheckFailed("session_unverified")
        slot = self.book.slots[prompt.key]
        if step == 9:
            require(entry.get("session") == "rebuilt" and entry.get("session_reason") == "epoch")
            self.thread = slot.key
            require(self.thread != old and old not in self.conn.threads)
            await verify_loaded(self.conn, {slot.key})
        else:
            require(entry.get("session") == "continued" and slot.key == self.thread)
            turns = await self.conn.rpc("thread/turns/list", threadId=slot.key)
            require(
                not turns.get("nextCursor") and [v["id"] for v in turns["data"]] == [slot.latest]
            )
            await self.book.discard(prompt.key, None)
            await verify_loaded(self.conn, set())
