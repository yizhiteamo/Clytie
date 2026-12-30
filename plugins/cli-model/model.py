"""Single-turn model. The caller retains the tool loop and its deadline."""

import asyncio

from clytie.sdk import QUOTA_UNKNOWN, PluginUnavailable
from clytie.sdk.types import ModelFeatures, ModelTurn

from .profiles import expand
from .protocol import decode, prepare
from .runner import CheckFailed, exchange, launch
from .sessions import Prompt, Row


def failure(code, quota=None):
    if code in ("deadline", "cancelled"):
        return ModelTurn(finish=code, usage={})
    return ModelTurn(finish="error", usage={}, error=dict(code=code, message=""), quota=quota)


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
            supports_images=bool(p.get("image_flag")),
            context_chars=p["context_chars"],
            warnings=["unisolated_agent"] if self.warning else [],
        )

    async def quota(self):
        return self.reader.latest if self.reader and self.reader.latest else QUOTA_UNKNOWN

    async def generate(self, req, cancel):
        cancel.raise_if_cancelled()
        if self.blocked:
            return failure(self.blocked)
        clock = self.ctx.clock
        if req.budget.deadline <= clock.now():
            return failure("deadline")
        job = asyncio.create_task(self.invoke(req, cancel))
        cancelled = asyncio.create_task(cancel.wait())
        timer = asyncio.create_task(clock.sleep_until(req.budget.deadline))
        try:
            await asyncio.wait([job, cancelled, timer], return_when=asyncio.FIRST_COMPLETED)
            if cancel.cancelled:
                return failure("cancelled")
            if timer.done():
                return failure("deadline")
            return await job
        finally:
            for task in (job, cancelled, timer):
                task.cancel()
            await asyncio.gather(job, cancelled, timer, return_exceptions=True)

    async def invoke(self, req, cancel):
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
        code = None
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
                    names if req.tools else None,
                    stats,
                    prompt=prompt,
                    wait=self.profile["wait_seconds"] - (started - queued),
                )
                if self.reader and self.reader.latest:
                    return turn.model_copy(update={"quota": self.reader.latest})
                return turn
            with exchange(self.ctx) as folder:
                data, images, names = await prepare(
                    req, folder, self.profile, self.ctx.assets, cancel, self.ctx.log
                )
                args = expand(
                    self.profile,
                    folder,
                    self.model,
                    self.effort,
                    schema=bool(req.tools),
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
                if self.image and result.returncode in (125, 126, 127):
                    raise CheckFailed("unavailable")
                turn = decode(result, self.profile, names if req.tools else None)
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
            if code == "invalid_response" and self.profile.get("preset") == "codex":
                stats["response_stage"] = exc.response_stage
        except (ValueError, TypeError):
            code = "invalid_request"
        finally:
            self.gate.release()
            self.ctx.log.info(
                "cli_model.call",
                profile=self.name,
                code=code,
                ms=round((self.ctx.clock.monotonic() - started) * 1000),
                exit_code=result.returncode if result else None,
                output_bytes=len(result.stdout) if result else stats.pop("output_bytes", 0),
                images=len(images),
                **stats,
            )
        if code not in ("busy", "cancelled"):
            await self.ctx.storage.set("last_error:" + self.name, code)
        return failure(
            code, self.reader.latest if code == "quota_exhausted" and self.reader else None
        )
