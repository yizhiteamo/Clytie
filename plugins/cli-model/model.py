"""Single-turn model. The caller retains the tool loop and its deadline."""

import asyncio
from contextlib import suppress

from clytie.sdk import QUOTA_UNKNOWN, PluginUnavailable
from clytie.sdk.types import ModelFeatures, ModelTurn

from .events import refusal
from .profiles import expand
from .protocol import decode, prepare
from .runner import CheckFailed, exchange, launch
from .sessions import Prompt, Row, SessionHandoff


def failure(code, quota=None, usage=None):
    if code in ("deadline", "cancelled"):
        return ModelTurn(finish=code, usage={})
    return ModelTurn(
        finish="error", usage=usage or {}, error=dict(code=code, message=""), quota=quota
    )


def stops_selection(code):
    return code.lower() in ("invalid_response", "incomplete_response") or refusal({"code": code})


class Model:
    def __init__(self, ctx, profile, name, model, effort, gate):
        self.ctx = ctx
        self.profile = profile
        self.name = name
        self.model = model
        self.effort = effort
        self.gate = gate
        self.reader = None
        self.resident = None
        self.verify = None
        self.image = None
        self.blocked = "check_required"
        self.warning = bool(profile and profile["agent"] and profile["runner"]["kind"] == "direct")
        if self.warning and not profile["allow_unisolated_agent"]:
            self.blocked = "unisolated_agent"

    def features(self):
        if self.blocked:
            raise PluginUnavailable(self.blocked)
        p = self.profile
        return ModelFeatures(
            agent_type=False,
            supports_tools=bool(p.get("schema_flag")),
            supports_image_reply=bool(p.get("image_flag") and p.get("schema_flag")),
            supports_images=bool(p.get("image_flag")),
            context_chars=p["context_chars"],
            warnings=["unisolated_agent"] if self.warning else [],
        )

    async def quota(self):
        return self.reader.latest if self.reader and self.reader.latest else QUOTA_UNKNOWN

    def _log(self, write, event, **fields):
        with suppress(Exception, asyncio.CancelledError):
            write(event, profile=self.name, **fields)

    async def generate(self, req, cancel):
        cancel.raise_if_cancelled()
        if self.blocked:
            return failure(self.blocked)
        clock = self.ctx.clock
        if req.budget.deadline <= clock.now():
            return failure("deadline")
        handoff = SessionHandoff()
        result = None
        try:
            result = await self._wait_for_result(req, cancel, handoff)
            return result
        finally:
            # A completed job may still lose the race, even during the final join.
            await handoff.finish(result)

    async def _wait_for_result(self, req, cancel, handoff):
        clock = self.ctx.clock
        job = asyncio.create_task(self.invoke(req, cancel, handoff))
        cancelled = asyncio.create_task(cancel.wait())
        timer = asyncio.create_task(clock.sleep_until(req.budget.deadline))
        try:
            await asyncio.wait([job, cancelled, timer], return_when=asyncio.FIRST_COMPLETED)
            stopped = self._stop_reason(cancel, req.budget.deadline)
        finally:
            for task in (job, cancelled, timer):
                task.cancel()
            await asyncio.gather(job, cancelled, timer, return_exceptions=True)

        if stopped and job.cancelled():
            return failure(stopped)
        turn = job.result()
        # The join is a real scheduling point. Check the budget again before
        # publishing a successful slot, without losing measured usage.
        if turn.finish in ("stop", "tool_calls"):
            stopped = stopped or self._stop_reason(cancel, req.budget.deadline)
        if stopped:
            return ModelTurn(finish=stopped, usage=turn.usage, quota=turn.quota)
        return turn

    def _stop_reason(self, cancel, deadline):
        if cancel.cancelled:
            return "deadline" if cancel.reason == "deadline" else "cancelled"
        if self.ctx.clock.now() >= deadline:
            return "deadline"
        return None

    async def invoke(self, req, cancel, handoff=None):
        # Verification runs under the same cancellation and deadline as the request.
        if self.verify is not None:
            await self.verify()
            if self.verify is not None:
                return failure("unavailable")
        if self.blocked:
            return failure(self.blocked)
        if self.resident and self.resident.ready.is_set() and not await self.resident.ensure():
            return failure("unavailable")
        if self.reader:
            self.reader.schedule()
            if low := self.reader.low():
                return failure("quota_exhausted", low)
        queued = self.ctx.clock.monotonic()
        if self.gate.locked():
            wait = self.profile["wait_seconds"]
            if not wait:
                return failure("busy")
            timer = asyncio.create_task(self.ctx.clock.sleep(wait))
            slot = asyncio.create_task(self.gate.acquire())
            acquired = False
            try:
                await asyncio.wait([timer, slot], return_when=asyncio.FIRST_COMPLETED)
                if not slot.done():
                    return failure("busy")
                acquired = slot.result()
            finally:
                timer.cancel()
                slot.cancel()
                if not acquired and slot.done() and not slot.cancelled() and slot.result():
                    self.gate.release()
        else:
            await self.gate.acquire()
        started = self.ctx.clock.monotonic()
        preserve = stops_selection if req.reply_image_candidates else None
        code = None
        status = None
        measured = None
        result = None
        images = []
        stats = dict(mode="resident", item_types=[], startup_warnings=0) if self.resident else {}
        try:
            if self.resident:
                rows = [] if req.session and self.profile.get("sessions") else None
                try:
                    instructions, text, images, names = await prepare(
                        req, None, self.profile, self.ctx.assets, cancel, self.ctx.log, rows=rows
                    )
                    prompt = (
                        Prompt(
                            req,
                            self.model,
                            self.effort,
                            instructions,
                            [Row(*r) for r in rows],
                            names,
                        )
                        if rows is not None
                        else None
                    )
                except BaseException:
                    conn = self.resident.connection
                    if conn and rows is not None:
                        await conn.sessions.preparation_failed(req.session, stats)
                    raise
                turn = await self.resident.call(
                    self.model,
                    self.effort,
                    instructions,
                    text,
                    images,
                    names if req.tools or names.selecting else None,
                    stats,
                    prompt=prompt,
                    handoff=handoff,
                    wait=self.profile["wait_seconds"] - (started - queued),
                )
                if self.reader and self.reader.latest:
                    return turn.model_copy(update={"quota": self.reader.latest})
                return turn
            with exchange(self.ctx, preserve=preserve) as folder:
                data, images, names = await prepare(
                    req, folder, self.profile, self.ctx.assets, cancel, self.ctx.log
                )
                args = expand(
                    self.profile,
                    folder,
                    self.model,
                    self.effort,
                    schema=bool(req.tools or names.selecting),
                    images=images,
                )
                remaining = (req.budget.deadline - self.ctx.clock.now()).total_seconds()
                if remaining <= 0:
                    raise TimeoutError
                result, _ = await launch(
                    self.ctx,
                    self.profile["runner"],
                    folder,
                    args,
                    data=data,
                    seconds=remaining,
                    image=self.image,
                )
                launch_failed = self.image and result.returncode in (125, 126, 127)
                if launch_failed and not (
                    names.selecting and self.profile.get("preset") == "codex"
                ):
                    raise CheckFailed("unavailable")
                turn = decode(
                    result,
                    self.profile,
                    names if req.tools or names.selecting else None,
                    failure="unavailable" if launch_failed else None,
                )
                return (
                    turn.model_copy(update={"quota": self.reader.latest})
                    if self.reader and self.reader.latest
                    else turn
                )
        except TimeoutError:
            code = "deadline"
        except (OSError, PluginUnavailable):
            code = "unavailable"
        except CheckFailed as exc:
            code = str(exc)
            measured = exc.usage
            if exc.cleanup_failed:
                status = "exchange_cleanup"
                self._log(self.ctx.log.warning, "cli_model.cleanup_failed", code=status)
        except (ValueError, TypeError):
            code = "invalid_request"
        finally:
            self.gate.release()
            self._log(
                self.ctx.log.info,
                "cli_model.call",
                code=code,
                ms=round((self.ctx.clock.monotonic() - started) * 1000),
                exit_code=result.returncode if result else None,
                output_bytes=len(result.stdout) if result else stats.pop("output_bytes", 0),
                images=len(images),
                **stats,
            )
        if code not in ("busy", "cancelled"):
            try:
                await self.ctx.storage.set("last_error:" + self.name, status or code)
            except Exception:
                if preserve is None or not preserve(code):
                    raise
                self._log(self.ctx.log.warning, "cli_model.status_write_failed")
        return failure(
            code,
            self.reader.latest
            if (code == "quota_exhausted" or measured is not None) and self.reader
            else None,
            measured,
        )
