"""Fetch admitted voice parts in memory and serialize recognition by arrival order."""

import asyncio
from collections import deque
from dataclasses import dataclass, field

from clytie.config.audio import transcription_hints
from clytie.sdk import AudioTooLong, CancelToken, MediaTooLarge
from clytie.sdk.types import MediaContent

from .audio_format import describe_audio


@dataclass
class AudioResult:
    status: str = "failed"
    size: int | None = None
    duration: float | None = None
    transcript: str | None = None


@dataclass(eq=False)
class VoiceSlot:
    download: asyncio.Event = field(default_factory=asyncio.Event)
    recognize: asyncio.Event = field(default_factory=asyncio.Event)


class VoiceIntake:
    def __init__(self, host, cid, clock, config):
        self.host, self.cid, self.clock = host, cid, clock
        self.hints = transcription_hints(config)
        audio = config.get("audio", {})
        self.plugin = audio.get("transcriber")
        self.language = audio.get("language")
        self.seconds = audio.get("max_seconds", 60)
        self.max_bytes = audio.get("max_bytes", 10 * 1024 * 1024)
        self.timeout = audio.get("timeout_s", 20)
        self.turns = deque()
        self.workers = set()
        self.stopping = asyncio.Event()

    def supported(self, channel):
        return (
            self.plugin
            and channel is not None
            and channel.features().supports_audio_fetch
            and self.host.allows_transcription(self.cid, self.plugin)
        )

    def stop(self):
        self.stopping.set()
        for slot in self.turns:
            slot.download.set()

    def _advance(self):
        # Only the oldest two parts may hold audio. Only the first may transcribe.
        if self.turns:
            self.turns[0].download.set()
            self.turns[0].recognize.set()
        if len(self.turns) > 1:
            self.turns[1].download.set()

    async def process(self, channel, part, record_id, index, ledger, finalization):
        slot = VoiceSlot()
        self.turns.append(slot)
        self._advance()
        cancel = CancelToken()
        result = AudioResult()
        started = None
        work = None

        def release(task):
            if task is not None:
                self.workers.discard(task)
                if not task.cancelled():
                    task.exception()
            self.turns.remove(slot)
            self._advance()

        try:
            if self.host.is_active(self.cid, self.plugin) and not self.stopping.is_set():
                await slot.download.wait()
                if (
                    not self.stopping.is_set()
                    and self.host.is_active(self.cid, self.plugin)
                    and self.host.allows_transcription(self.cid, self.plugin)
                ):
                    started = self.clock.monotonic()
                    work = asyncio.create_task(self._recognize(channel, part, slot, cancel, result))
                    self.workers.add(work)
                    work.add_done_callback(release)
                    result = await self._bounded_result(work, started, result)
        finally:
            cancel.cancel()
            if work is None:
                release(None)
            elif not work.done():
                work.cancel()
        elapsed = round((self.clock.monotonic() - started) * 1000) if started is not None else 0
        await finalization.persist(
            ledger.update_media,
            record_id,
            index,
            result.status,
            transcript=result.transcript,
            duration_s=result.duration,
            audio_metrics={"size_bytes": result.size, "elapsed_ms": elapsed},
        )

    async def _bounded_result(self, work, started, result):
        timer = asyncio.create_task(self.clock.sleep(self.timeout))
        stop = asyncio.create_task(self.stopping.wait())
        try:
            done, _ = await asyncio.wait((work, timer, stop), return_when=asyncio.FIRST_COMPLETED)
            if (
                work in done
                and not work.cancelled()
                and not self.stopping.is_set()
                and self.clock.monotonic() - started < self.timeout
            ):
                return work.result()
            # A late decoder might still own and mutate its result.
            return AudioResult(size=result.size, duration=result.duration)
        finally:
            timer.cancel()
            stop.cancel()

    async def _recognize(self, channel, part, slot, cancel, result):
        try:
            content = await channel.fetch_media(part, cancel, max_bytes=self.max_bytes)
            cancel.raise_if_cancelled()
            result.size = len(content.data)
            if result.size > self.max_bytes:
                raise MediaTooLarge()
            media_type, result.duration = describe_audio(content.data)
            if result.duration is not None and result.duration > self.seconds:
                result.status = "too_long"
                return result
            audio = MediaContent(data=content.data, media_type=media_type)
            await slot.recognize.wait()
            cancel.raise_if_cancelled()
            transcript = await self.host.invoke(
                self.cid,
                self.plugin,
                "transcriber",
                "transcriber",
                audio,
                self.language,
                self.seconds,
                cancel,
                self.hints,
                method="transcribe",
            )
            cancel.raise_if_cancelled()
            if transcript.duration_s is not None:
                result.duration = transcript.duration_s
            if result.duration is not None and result.duration > self.seconds:
                result.status = "too_long"
            elif transcript.no_speech or not transcript.text.strip():
                result.status = "no_speech"
            else:
                result.status = "ok"
                result.transcript = transcript.text.strip()[:1000]
        except AudioTooLong as exc:
            result.status = "too_long"
            result.duration = getattr(exc, "duration_s", None)
        except MediaTooLarge:
            result.status = "too_large"
        except Exception:
            # Platform references, decoder messages and text are private.
            result.status = "failed"
        return result
