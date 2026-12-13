"""Read the CLI subscription windows via its short-lived stdio client."""

import asyncio
import json
import secrets
from datetime import datetime, timedelta, timezone

from clytie.sdk import CancelToken
from clytie.sdk.types import QuotaSnapshot, QuotaWindow

from .presets import codex
from .runner import command, docker_args, exchange


async def rpc(handle):
    cancel = CancelToken()

    async def send(**data):
        await handle.write((json.dumps(data) + "\n").encode())

    async def receive(index):
        while line := await handle.read_line(cancel):
            event = json.loads(line)
            if event.get("id") == index:
                return event["result"]
        raise ValueError("missing quota response")

    await send(
        id=1, method="initialize", params={"clientInfo": {"name": "cli_model", "version": "1.0"}}
    )
    await receive(1)
    await send(method="initialized")
    await send(id=2, method="account/rateLimits/read")
    return (await receive(2))["rateLimits"]


async def query(ctx, profile, image):
    args = [
        profile["command"][0],
        "app-server",
        "--stdio",
        "--strict-config",
        *(arg for name in codex.DISABLED for arg in ("--disable", name)),
        "--enable",
        "skip_host_skill_discovery",
        *(arg for opt in codex.OPTIONS for arg in ("-c", opt)),
    ]
    runner = profile["runner"]
    with exchange(ctx) as folder:
        name = None
        if runner["kind"] == "docker":
            name = "clytie-cli-" + secrets.token_hex(16)
            args = [*docker_args(name, folder, runner), image, *args]
        elif runner["kind"] == "wrapper":
            args = [*runner["prefix"], *args]
        handle = None
        try:
            handle = await ctx.subprocess.start(args)
            raw = await rpc(handle)
        finally:
            try:
                if handle:
                    await handle.stop()
            finally:
                if name:
                    await command(ctx, ["docker", "kill", name])
    return snapshot(ctx, raw)


def snapshot(ctx, raw):
    windows = []
    for key in ("primary", "secondary"):
        value = raw.get(key)
        if not value or "usedPercent" not in value:
            continue
        reset = value.get("resetsAt")
        windows.append(
            QuotaWindow(
                name=key,
                remaining_ratio=(100 - value["usedPercent"]) / 100,
                resets_at=datetime.fromtimestamp(reset, timezone.utc)
                if reset is not None
                else None,
            )
        )
    if not windows:
        raise ValueError("empty quota")
    return QuotaSnapshot(source="codex_rate_limits", observed_at=ctx.clock.now(), windows=windows)


async def history(ctx, name, *, prune=False):
    values = await ctx.storage.get("quota:" + name) or []
    cutoff = ctx.clock.now() - timedelta(days=14)
    retained = [
        row
        for row in values
        if datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00")) >= cutoff
    ]
    if prune and len(values) != len(retained):
        await ctx.storage.set("quota:" + name, retained)
    return retained


class Reader:
    def __init__(self, ctx, name, profile, image, resident=None):
        self.resident = resident
        self.ctx, self.name, self.profile, self.image = ctx, name, profile, image
        self.latest = self.task = self.at = None

    async def load(self):
        rows = await history(self.ctx, self.name, prune=True)
        if rows:
            self.latest = QuotaSnapshot.model_validate(rows[-1])
        self.schedule()

    def schedule(self):
        if self.task and not self.task.done():
            return
        now = self.ctx.clock.monotonic()
        if self.at is not None and now - self.at < 600:
            return
        self.at = now
        self.task = asyncio.create_task(self.refresh())

    async def refresh(self):
        ctx = self.ctx
        timer = asyncio.create_task(ctx.clock.sleep(20))
        job = asyncio.create_task(
            self.resident.quota() if self.resident else query(ctx, self.profile, self.image)
        )
        try:
            await asyncio.wait([job, timer], return_when=asyncio.FIRST_COMPLETED)
            if not job.done():
                raise TimeoutError
            self.latest = job.result()
            rows = await history(ctx, self.name)
            rows.append(self.latest.model_dump(mode="json"))
            await ctx.storage.set("quota:" + self.name, rows)
        except Exception as exc:
            ctx.log.warning(
                "cli_model.quota_failed",
                profile=self.name,
                code="deadline" if isinstance(exc, TimeoutError) else "quota_unavailable",
            )
        finally:
            timer.cancel()
            job.cancel()
            await asyncio.gather(job, timer, return_exceptions=True)

    def low(self):
        minimum = self.profile["quota"].get("min_remaining_ratio")
        now = self.ctx.clock.now()
        if (
            not minimum
            or not self.latest
            or not timedelta(0) <= now - self.latest.observed_at < timedelta(hours=1)
        ):
            return None
        windows = [
            w
            for w in self.latest.windows
            if w.remaining_ratio < minimum and (not w.resets_at or w.resets_at > now)
        ]
        if windows:
            return self.latest.model_copy(update={"windows": windows})

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
