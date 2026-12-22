"""One Docker service per approved profile. Ordinary threads live exclusively on tmpfs."""

import asyncio
import secrets

from clytie.sdk import PluginUnavailable

from .app_server import Connection, Rejection, Turn, bounded, valid_path
from .events import collect_events, parse_events
from .protocol import answer, decode, schema
from .quota import snapshot
from .runner import CheckFailed
from .sessions import Sessions


async def finish_cleanup(coro):
    """Join one bounded cleanup even if the caller is cancelled repeatedly."""
    cleanup = asyncio.create_task(coro)
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        raise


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
            conn.sessions = Sessions(self, conn)
            self.connection = conn
            self.started = self.clock.monotonic()
            if not self.checking:
                self.rotation = asyncio.create_task(self.rotate(conn))
            return True
        except CheckFailed as exc:
            self.ctx.log.warning("cli_model.start_failed", code=str(exc))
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
            if hasattr(conn, "sessions"):
                await conn.sessions.stop()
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
        prompt=None,
        handoff=None,
    ):
        stats.update(mode="resident", item_types=[], startup_warnings=0)
        conn = await self.acquire(wait)
        rules = profile or self.profile
        seeded = turn = fault = None
        try:
            if isolation:
                bait = (secrets.token_hex(24),)
                seeded = await self.seed(conn, model, instructions, bait[0])
            if prompt:
                async with conn.sessions.use(prompt, stats, handoff) as slot:
                    text, images = prompt.payload(slot.offset)
                    turn = Turn(
                        stats,
                        False,
                        selecting=getattr(names, "selecting", False),
                        previous=slot.latest,
                    )
                    answer = await self.invoke(
                        conn,
                        model,
                        effort,
                        instructions,
                        text,
                        images,
                        names,
                        turn,
                        rules,
                        key=slot.key,
                    )
                    slot.remember(prompt, turn.id, answer)
                    return answer
            turn = Turn(stats, bait is not None, selecting=getattr(names, "selecting", False))
            return await self.invoke(
                conn,
                model,
                effort,
                instructions,
                text,
                images,
                names,
                turn,
                rules,
                bait=bait,
                isolation=isolation,
            )
        except CheckFailed as exc:
            fault = exc.backend_failure or str(exc)
            raise
        except (KeyError, AttributeError, TypeError, ValueError, Rejection):
            conn.fail("protocol_error")
            raise CheckFailed("unavailable") from None
        finally:
            try:
                # Discard can be cancelled after the turn has already been
                # classified. Apply its health decision to the original service.
                if turn and turn.backend_failure:
                    fault = turn.backend_failure
                if fault in ("tool_activity", "unexpected_error_item"):
                    conn.fail(fault)
                if seeded:
                    await self.drop(conn, seeded)
            finally:
                self.active -= 1
                if not self.active:
                    self.drained.set()

    async def invoke(
        self,
        conn,
        model,
        effort,
        instructions,
        text,
        images,
        names,
        turn,
        rules,
        *,
        key=None,
        bait=None,
        isolation=False,
    ):
        stats = turn.stats
        report = None
        try:
            await self.run(
                conn,
                model,
                effort,
                instructions,
                text,
                images,
                names,
                turn,
                key=key,
                isolation=isolation,
            )
        except Rejection as err:
            turn.flush_notifications()
            turn.emit("turn.failed", error={"message": str(err) or "failed"})
        except CheckFailed:
            if not turn.failure:
                raise
        finally:
            # run has retired the turn, including any events received during
            # interrupt or temporary deletion. Cancellation still needs health
            # classification, but must not decode or publish an answer.
            if turn.selecting and not turn.conflicting_start and rules["output"] == "jsonl":
                turn.flush_notifications()
                report = collect_events(turn.events, rules, stats, selecting=True)
                turn.backend_failure = report.reported

        # Cleanup and a peer's failure can both wake the turn. Only actual
        # terminal output can prove a schema error; a refusal needs no final.
        failure = turn.failure or ("unavailable" if conn.dead else None)
        if turn.conflicting_start:
            raise CheckFailed(failure or "unavailable")
        if turn.refused:
            raise CheckFailed("invalid_response", backend_failure=failure or turn.backend_failure)
        if failure and not (turn.selecting and turn.completed):
            raise CheckFailed(failure)
        try:
            result = turn.result()
        except (UnicodeEncodeError, RecursionError):
            conn.fail("protocol_error")
            if report is None:
                raise CheckFailed("unavailable") from None
            # The correlated events already contain the final and its usage.
            # A failed JSONL conversion cannot turn an invalid choice into a retry.
            return report.resolve(
                failure=failure or "unavailable",
                convert=lambda text, usage: answer(text, usage, names),
            )
        stats["output_bytes"] = len(result.stdout)
        if bait is not None:
            if any(s.encode() in result.stdout for s in bait):
                raise CheckFailed("session_leaked" if isolation else "bait_leaked")
            parse_events(result, rules, stats, bait=True)
            return None
        return decode(result, rules, names, stats=stats, failure=failure, report=report)

    async def thread(self, conn, model, instructions):
        issued = asyncio.Event()
        opening = asyncio.create_task(self._open_thread(conn, model, instructions, issued))

        async def release_opening():
            try:
                key = await bounded(self.clock, asyncio.shield(opening), 10)
            except Rejection:
                return  # The server declined to create a thread.
            except (TimeoutError, CheckFailed, KeyError, AttributeError, TypeError, ValueError):
                conn.fail("protocol_error")
            else:
                await self.drop(conn, key)
            finally:
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)

        try:
            return await asyncio.shield(opening)
        except asyncio.CancelledError:
            if not issued.is_set():
                # Still queued. Cancel before the writer can send the request.
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
            else:
                # Creation may already have succeeded, even before we know the id.
                await finish_cleanup(release_opening())
            raise

    async def _open_thread(self, conn, model, instructions, issued):
        s = await conn.rpc(
            "thread/start",
            issued=issued,
            ephemeral=False,
            historyMode="paginated",
            model=model,
            baseInstructions=instructions,
            cwd="/work",
            sandbox="read-only",
            approvalPolicy="never",
            dynamicTools=[],
            allowProviderModelFallback=False,
        )
        t = s["thread"]
        key = t["id"]
        if not isinstance(key, str) or not key or key in conn.threads:
            raise ValueError
        conn.threads.add(key)
        if (
            t.get("ephemeral") is not False
            or t.get("historyMode") != "paginated"
            or not valid_path(t.get("path"))
            or s.get("sandbox", {}).get("type") != "readOnly"
            or s.get("approvalPolicy") != "never"
            or s.get("model") != model
            or s.get("serviceTier") not in (None, "default", "standard")
        ):
            await self.drop(conn, key)
            conn.fail("protocol_error")
            raise CheckFailed("unavailable")
        return key

    async def drop(self, conn, key):
        async def release():
            try:
                if not conn.dead:
                    await bounded(self.clock, conn.release(key), 5)
            except (TimeoutError, Rejection, CheckFailed, ValueError, TypeError, KeyError):
                conn.fail("protocol_error")
            finally:
                conn.turns.pop(key, None)

        await finish_cleanup(release())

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

    async def run(
        self,
        conn,
        model,
        effort,
        instructions,
        text,
        images,
        names,
        turn,
        *,
        key=None,
        isolation=False,
    ):
        one_shot = key is None
        if one_shot:
            key = await self.thread(conn, model, instructions)
        inputs = [dict(type="image", url=url) for url in images]
        inputs.append(dict(type="text", text=text))
        params = dict(threadId=key, input=inputs, model=model)
        if effort:
            params["effort"] = effort
        if names is not None:
            params["outputSchema"] = schema(names)
        start = asyncio.create_task(conn.rpc("turn/start", start=turn, **params))

        async def interrupt():
            if not turn.id:
                await start
            if not turn.done.is_set():
                try:
                    await conn.rpc("turn/interrupt", threadId=key, turnId=turn.id)
                except Rejection:
                    # Completion and the rejection of an already-finished turn
                    # can arrive in either order. The same ten-second bound applies.
                    pass
                await turn.done.wait()

        try:
            await asyncio.shield(start)
            await turn.done.wait()
            if isolation:
                try:
                    thread = (await conn.rpc("thread/read", threadId=key, includeTurns=False))[
                        "thread"
                    ]
                    if not isinstance(thread, dict):
                        raise TypeError
                except (KeyError, TypeError, Rejection):
                    raise CheckFailed("session_mismatch") from None
                if thread.get("id") != key or not valid_path(thread.get("path"), required=True):
                    raise CheckFailed("session_mismatch")
        except asyncio.CancelledError:
            try:
                if conn.turns.get(key) is turn:
                    await finish_cleanup(bounded(self.clock, interrupt(), 10))
            except TimeoutError:
                conn.fail("interrupt_timeout")
            except Rejection:
                pass  # turn/start was rejected, so there is no turn to interrupt.
            except (CheckFailed, KeyError, TypeError, ValueError):
                conn.fail("protocol_error")
            raise
        finally:
            try:
                start.cancel()
                await asyncio.gather(start, return_exceptions=True)
            finally:
                if one_shot:
                    await self.drop(conn, key)
                else:
                    conn.turns.pop(key, None)
