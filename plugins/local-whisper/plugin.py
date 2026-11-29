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
                self.ctx.log.info("whisper.ready", model=self.model, device=value["device"])
            elif value.get("error") in ("dependency_missing", "model_unavailable"):
                self._status = value["error"]
            else:
                self._status = "worker_exited"
        except Exception:
            self._status = "worker_exited"
        await self.ctx.state.set({"status": self._status})

    async def _release(self):
        if self._startup is not None:
            self._startup.cancel()
            await asyncio.gather(self._startup, return_exceptions=True)
            self._startup = None
        worker, self._worker = self._worker, None
        if worker is not None:
            await worker.stop(timeout_s=0.1)

    async def stop(self):
        self._status = "stopped"
        jobs = tuple(self._jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await self._release()

    async def transcribe(self, audio, *, language, max_seconds, cancel):
        cancel.raise_if_cancelled()
        job = asyncio.create_task(self._transcribe(audio, language, max_seconds, cancel))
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

    async def _transcribe(self, audio, language, max_seconds, cancel):
        async with self._lock:
            cancel.raise_if_cancelled()
            if self._status in ("dependency_missing", "model_unavailable", "stopped"):
                raise PluginUnavailable(self._status)
            if self._status == "loading":
                raise PluginUnavailable("loading")
            if (
                self._worker is None
                or self._status == "worker_exited"
                or self._worker.returncode is not None
            ):
                await self._release()
                await self._launch()
            if self._status != "ready":
                raise PluginUnavailable(self._status)
            worker = self._worker
            started = self.ctx.clock.monotonic()
            try:
                header = {"size": len(audio.data), "language": language, "max_seconds": max_seconds}
                await worker.write(json.dumps(header, allow_nan=False).encode() + b"\n")
                await worker.write(audio.data)
                line = await worker.read_line(cancel)
                value = json.loads(line) if line else {}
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
                if self._status != "stopped":
                    self._status = "worker_exited"
                    await self._release()
                    await self.ctx.state.set({"status": self._status})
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
