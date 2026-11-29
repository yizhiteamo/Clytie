"""本机转写插件。模型和音频解码器只加载到工作子进程中。"""

import asyncio
import json
import sys
from pathlib import Path

from clytie.sdk import AudioTooLong, CancelToken, PluginUnavailable, Transcript

from .models import model_directory


class Plugin:
    def __init__(self):
        self._worker = None
        self._startup = None
        self._reply = None
        self._status = "stopped"
        self._lock = asyncio.Lock()
        self._jobs = set()

    async def start(self, ctx):
        self.ctx = ctx
        config = ctx.config
        self.model = config.get("model", "large-v3-turbo")
        directory = model_directory(ctx.storage.path, self.model)
        self.args = [
            sys.executable,
            "-I",
            str(Path(__file__).resolve().with_name("worker.py")),
            str(directory),
            config.get("device", "auto"),
            config.get("compute_type", ""),
            "1" if config.get("preload", True) else "0",
        ]
        await self._launch()

    def create_transcriber(self):
        return self

    async def _launch(self):
        self._worker = await self.ctx.subprocess.start(self.args, max_line_bytes=32 * 1024)
        self._status = "loading"
        await self.ctx.state.set({"status": "loading"})
        self._startup = asyncio.create_task(self._ready(self._worker))

    async def _ready(self, worker):
        try:
            line = await worker.read_line(CancelToken())
            value = json.loads(line) if line else {}
            if value.get("ready") is True and value.get("device") in ("cpu", "cuda"):
                self._status = "ready"
                self._reply = asyncio.create_task(self._read_reply(worker))
                self.ctx.log.info("whisper.ready", model=self.model, device=value["device"])
            elif value.get("error") in ("dependency_missing", "model_unavailable"):
                self._status = value["error"]
            else:
                self._status = "worker_exited"
        except Exception:
            self._status = "worker_exited"
        await self.ctx.state.set({"status": self._status})

    async def _read_reply(self, worker):
        # Keep one read pending even between requests, so an idle exit wakes the plugin.
        try:
            line = await worker.read_line(CancelToken())
        except Exception:
            line = None
        if not line and self._status == "ready" and self._worker is worker:
            self._schedule_restart()
        return line

    def _schedule_restart(self):
        self._status = "loading"
        self._startup = asyncio.create_task(self._restart())

    async def _restart(self):
        try:
            await self._close_worker()
            await self._launch()
        except Exception:
            self._status = "worker_exited"
            await self.ctx.state.set({"status": self._status})

    async def _close_worker(self):
        if self._reply is not None:
            self._reply.cancel()
            await asyncio.gather(self._reply, return_exceptions=True)
            self._reply = None
        if self._worker is not None:
            await self._worker.stop(timeout_s=0.1)
            self._worker = None

    async def stop(self):
        self._status = "stopped"
        jobs = list(self._jobs)
        if self._startup is not None:
            jobs.append(self._startup)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self._startup = None
        await self._close_worker()

    async def transcribe(self, audio, *, language, max_seconds, hints: list[str] = [], cancel):
        cancel.raise_if_cancelled()
        job = asyncio.create_task(self._transcribe(audio, language, max_seconds, cancel, hints))
        self._jobs.add(job)
        cancelled = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait((job, cancelled), return_when=asyncio.FIRST_COMPLETED)
            cancel.raise_if_cancelled()
            return await job
        finally:
            job.cancel()
            cancelled.cancel()
            await asyncio.gather(job, cancelled, return_exceptions=True)
            self._jobs.discard(job)

    async def _transcribe(self, audio, language, max_seconds, cancel, hints):
        async with self._lock:
            cancel.raise_if_cancelled()
            worker = self._worker
            if self._status in ("dependency_missing", "model_unavailable"):
                reason = self._status
                if worker is not None and worker.returncode is not None:
                    self._schedule_restart()
                raise PluginUnavailable(reason)
            if self._status == "worker_exited" or (
                self._status == "ready" and worker.returncode is not None
            ):
                self._schedule_restart()
            if self._status != "ready":
                raise PluginUnavailable(self._status)
            reply = self._reply
            started = self.ctx.clock.monotonic()
            try:
                header = {
                    "size": len(audio.data),
                    "language": language,
                    "max_seconds": max_seconds,
                    "hints": hints,
                }
                await worker.write(json.dumps(header, allow_nan=False).encode() + b"\n")
                await worker.write(audio.data)
                line = await asyncio.shield(reply)
                value = json.loads(line) if line else {}
                if value.get("error") != "model_unavailable" and line:
                    self._reply = asyncio.create_task(self._read_reply(worker))
                if value.get("error") == "too_long":
                    raise AudioTooLong(value["duration_s"])
                if value.get("error") == "model_unavailable":
                    self._status = "model_unavailable"
                    await self.ctx.state.set({"status": self._status})
                    raise PluginUnavailable(self._status)
                result = Transcript.model_validate(value["result"])
            except (AudioTooLong, PluginUnavailable):
                raise
            except (Exception, asyncio.CancelledError) as exc:
                # 只要这一条的协议未完成，就停止进程，防止迟到的转写被下一条误收。
                if self._worker is worker and self._status == "ready":
                    self._schedule_restart()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise RuntimeError("transcription_failed") from None
            self.ctx.log.info(
                "whisper.transcribed",
                status="no_speech" if result.no_speech else "ok",
                duration_s=result.duration_s,
                elapsed_s=self.ctx.clock.monotonic() - started,
            )
            return result
