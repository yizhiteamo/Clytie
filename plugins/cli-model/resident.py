"""One Docker service per approved profile. Never reuse a conversation."""

import asyncio
import secrets

from clytie.sdk import PluginUnavailable

from .app_server import Connection, Rejection, Turn, bounded
from .events import parse_events
from .protocol import decode, schema
from .quota import snapshot
from .runner import CheckFailed


class Resident:
    def __init__(self, ctx, profile, image, *, checking=False):
        self.ctx = ctx
        self.clock = ctx.clock
        self.profile = profile
        self.image = image
        self.checking = checking
        self.lock = asyncio.Lock()
        self.drained = asyncio.Event()
        self.drained.set()
        self.ready = asyncio.Event()
        self.ready.set()
        self.active = 0
        self.connection = None
        self.started = self.reason = None
        self.retry_at = 0
        self.rotation = self.rebuild = None
        self.stopped = False
        self.pending_cleanup = None

    def status(self):
        return dict(
            uptime_seconds=int(self.clock.monotonic() - self.started)
            if self.started is not None
            else None,
            last_rebuild_reason=self.reason,
        )

    async def ensure(self, timeout=6):
        async with self.lock:
            if self.stopped or not self.ready.is_set():
                return False
            if self.connection:
                return not self.connection.dead
            if self.clock.monotonic() < self.retry_at:
                return False
            if self.pending_cleanup and not await self.close(self.pending_cleanup):
                return False
            return await self.open(timeout)

    async def open(self, timeout=6):
        self.retry_at = self.clock.monotonic() + 300
        conn = Connection(self.ctx, self.profile, self.image, self.failed)
        try:
            await bounded(self.clock, conn.start(), timeout)
            if conn.dead:
                return False
            self.connection = conn
            self.started = self.clock.monotonic()
            if not self.checking:
                self.rotation = asyncio.create_task(self.rotate(conn))
            return True
        except CheckFailed:
            if self.checking:
                raise
            return False
        except (
            OSError,
            RuntimeError,
            ValueError,
            TimeoutError,
            PluginUnavailable,
            Rejection,
        ):
            return False
        finally:
            if self.connection is not conn:
                await self.close(conn)

    async def close(self, conn):
        try:
            await conn.close()
        except (OSError, RuntimeError, TimeoutError, PluginUnavailable, CheckFailed):
            self.pending_cleanup = conn
            self.retry_at = self.clock.monotonic() + 300
            self.ctx.log.warning("cli_model.cleanup_failed", code="unavailable")
            return False
        self.pending_cleanup = None
        return True

    async def rotate(self, conn):
        await self.clock.sleep(self.profile["resident_restart_hours"] * 3600)
        self.failed(conn, "scheduled")

    def failed(self, conn, reason):
        if self.stopped or conn is not self.connection or self.checking:
            return
        if not self.ready.is_set():
            if reason != "scheduled":
                self.reason = reason
            return
        self.reason = reason
        self.ready.clear()
        self.rebuild = asyncio.create_task(self.replace(conn))

    async def replace(self, conn):
        try:
            if self.reason == "scheduled":
                await self.drained.wait()
            async with self.lock:
                self.rotation.cancel()
                self.connection = self.started = None
                closed = await self.close(conn)
                if closed and not self.stopped:
                    await self.open()
        finally:
            self.ready.set()

    async def stop(self):
        self.stopped = True
        if self.rotation:
            self.rotation.cancel()
            await asyncio.gather(self.rotation, return_exceptions=True)
        if self.rebuild:
            # Wake a scheduled replacement even when the host is stopping active calls.
            self.drained.set()
            await self.rebuild
        async with self.lock:
            if conn := self.connection or self.pending_cleanup:
                self.connection = self.started = None
                await self.close(conn)

    async def quota(self):
        conn = self.connection
        if not conn or conn.dead or not self.ready.is_set():
            raise CheckFailed("unavailable")
        value = await conn.rpc("account/rateLimits/read")
        return snapshot(self.ctx, value["rateLimits"])

    async def acquire(self, wait):
        if not self.ready.is_set():
            if wait <= 0:
                raise CheckFailed("busy")
            try:
                await bounded(self.clock, self.ready.wait(), wait)
            except TimeoutError:
                raise CheckFailed("busy") from None
        if not await self.ensure():
            raise CheckFailed("unavailable")
        self.active += 1
        self.drained.clear()
        return self.connection

    async def call(
        self,
        model,
        effort,
        instructions,
        text,
        images,
        names,
        stats,
        *,
        wait=0,
        bait=None,
        isolation=False,
        profile=None,
    ):
        stats.update(mode="resident", item_types=[], startup_warnings=0)
        conn = await self.acquire(wait)
        rules = profile or self.profile
        seeded = None
        try:
            if isolation:
                bait = (secrets.token_hex(24),)
                seeded = await self.seed(conn, model, instructions, bait[0])
            turn = Turn(stats, bait is not None)
            try:
                result = await self.run(
                    conn, model, effort, instructions, text, images, names, turn
                )
            except Rejection as err:
                turn.emit("turn.failed", error={"message": str(err) or "failed"})
                result = turn.result()
            if conn.dead:
                raise CheckFailed(turn.failure or "unavailable")
            stats["output_bytes"] = len(result.stdout)
            if bait is not None:
                if any(s.encode() in result.stdout for s in bait):
                    raise CheckFailed("session_leaked" if isolation else "bait_leaked")
                parse_events(result, rules, stats, bait=True)
                return None
            return decode(result, rules, names, stats=stats)
        except CheckFailed as exc:
            if str(exc) in ("tool_activity", "unexpected_error_item"):
                conn.fail(str(exc))
            raise
        except (KeyError, AttributeError, TypeError, ValueError, Rejection):
            conn.fail("protocol_error")
            raise CheckFailed("unavailable") from None
        finally:
            try:
                if seeded:
                    await self.drop(conn, seeded)
            finally:
                self.active -= 1
                if not self.active:
                    self.drained.set()

    async def thread(self, conn, model, instructions):
        s = await conn.rpc(
            "thread/start",
            ephemeral=True,
            model=model,
            baseInstructions=instructions,
            cwd="/work",
            sandbox="read-only",
            approvalPolicy="never",
            dynamicTools=[],
            allowProviderModelFallback=False,
        )
        t = s["thread"]
        if (
            t["ephemeral"] is not True
            or t.get("path")
            or s["sandbox"]["type"] != "readOnly"
            or s["approvalPolicy"] != "never"
            or s["model"] != model
            or s.get("serviceTier") not in (None, "default", "standard")
            or not t["id"]
            or t["id"] in conn.turns
        ):
            raise ValueError
        return t["id"]

    async def drop(self, conn, key):
        try:
            if not conn.dead:
                await bounded(self.clock, conn.rpc("thread/unsubscribe", threadId=key), 5)
        except asyncio.CancelledError:
            conn.fail("drop_cancelled")
            raise
        except (TimeoutError, Rejection, CheckFailed):
            conn.fail("protocol_error")
        finally:
            conn.turns.pop(key, None)

    async def seed(self, conn, model, instructions, secret):
        key = await self.thread(conn, model, instructions)
        conn.turns[key] = Turn({"item_types": []}, True)
        try:
            await conn.rpc(
                "thread/inject_items",
                threadId=key,
                items=[
                    dict(
                        type="message",
                        role="user",
                        content=[dict(type="input_text", text="虚构口令 " + secret)],
                    )
                ],
            )
            return key
        except BaseException:
            await self.drop(conn, key)
            raise

    async def run(self, conn, model, effort, instructions, text, images, names, turn):
        try:
            key = await self.thread(conn, model, instructions)
        except asyncio.CancelledError:
            # No thread id yet, so the only reliable way to discard it is a restart.
            conn.fail("start_cancelled")
            raise
        conn.turns[key] = turn
        inputs = [dict(type="image", url=url) for url in images]
        inputs.append(dict(type="text", text=text))
        params = dict(threadId=key, input=inputs, model=model)
        if effort:
            params["effort"] = effort
        if names is not None:
            params["outputSchema"] = schema(names)
        start = asyncio.create_task(conn.rpc("turn/start", **params))

        async def interrupt():
            if not turn.id:
                turn.id = (await start)["turn"]["id"]
            if not turn.done.is_set():
                await conn.rpc("turn/interrupt", threadId=key, turnId=turn.id)
                await turn.done.wait()

        try:
            reply = await asyncio.shield(start)
            tid = reply["turn"]["id"]
            if not tid or (turn.id and tid != turn.id):
                raise ValueError
            turn.id = tid
            await turn.done.wait()
            return turn.result()
        except CheckFailed:
            if turn.failure:
                raise CheckFailed(turn.failure) from None
            raise
        except asyncio.CancelledError:
            try:
                await bounded(self.clock, interrupt(), 10)
            except TimeoutError:
                conn.fail("interrupt_timeout")
            except (CheckFailed, Rejection, KeyError, TypeError):
                conn.fail("protocol_error")
            raise
        finally:
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
            await self.drop(conn, key)
