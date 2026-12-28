"""Normalize inbound image bytes before publication to the asset store."""

import asyncio
from dataclasses import dataclass
from io import BytesIO
from itertools import count

from PIL import Image

from clytie.plugin_host.http import ResponseTooLarge, media_download_limit
from clytie.sdk import CancelToken

MAX_IMAGE_PIXELS = 50_000_000
IMAGE_TIMEOUT_S = 15


def detach_media(parts):
    """Keep download handles outside the ledger, in the same order as the rendered parts."""
    images, audio = {}, {}

    def detach(part, index, sequence=None):
        if part.type == "forward":
            if sequence is None:
                sequence = count()
            messages = []
            for row in part.messages:
                clean = [detach(child, index, sequence) for child in row.parts]
                messages.append(row.model_copy(update={"parts": clean}))
            return part.model_copy(update={"messages": messages})
        if part.type == "image":
            images[index, next(sequence) if sequence is not None else -1] = part
        elif part.type == "audio":
            if sequence is None:
                audio[index] = part
        else:
            return part
        return part.model_copy(update={"asset": None, "raw_ref": None})

    clean = [detach(part, index) for index, part in enumerate(parts)]
    return clean, images, audio


class ImageFetcher:
    """One instance per companion. Timed-out decoders retain their slot until exit."""

    def __init__(self, clock, max_bytes):
        self.clock = clock
        self.max_bytes = max_bytes
        self.slots = asyncio.Semaphore(2)
        self.workers = set()

    async def fetch(self, channel, part):
        await self.slots.acquire()
        cancel = CancelToken()
        binding = media_download_limit.set(self.max_bytes)
        try:
            download = asyncio.create_task(channel.fetch_media(part, cancel))
        finally:
            media_download_limit.reset(binding)
        timer = asyncio.create_task(self.clock.sleep(IMAGE_TIMEOUT_S))
        decoder = None
        try:
            done, _ = await asyncio.wait((download, timer), return_when=asyncio.FIRST_COMPLETED)
            if timer in done:
                raise TimeoutError
            content = download.result()
            decoder = asyncio.create_task(
                asyncio.to_thread(normalize_image, content.data, self.max_bytes)
            )
            done, _ = await asyncio.wait((decoder, timer), return_when=asyncio.FIRST_COMPLETED)
            if timer in done:
                raise TimeoutError
            return "ok", decoder.result()
        except ResponseTooLarge:
            return "too_large", None
        except ValueError as exc:
            code = exc.args[0] if exc.args else None
            return (code if code in ("too_large", "unsupported") else "failed"), None
        except Exception:
            return "failed", None
        finally:
            cancel.cancel()
            download.cancel()
            timer.cancel()
            cleanup = asyncio.create_task(self._release(download, timer, decoder))
            self.workers.add(cleanup)
            cleanup.add_done_callback(self.workers.discard)

    async def _release(self, download, timer, decoder):
        pending = [download, timer]
        if decoder is not None:
            pending.append(decoder)
        try:
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self.slots.release()

    async def inspect_outgoing(self, inspect, cancel, *, timeout_s=IMAGE_TIMEOUT_S, track=None):
        """Keep active Pillow workers within the fetcher's shared decoder limit."""
        cancel.raise_if_cancelled()
        started = False

        async def in_slot():
            nonlocal started
            async with self.slots:
                cancel.raise_if_cancelled()
                started = True
                return await asyncio.to_thread(inspect)

        worker = asyncio.create_task(in_slot())
        if track:
            track(worker)
        cancelled = asyncio.create_task(cancel.wait())
        timer = asyncio.create_task(self.clock.sleep(timeout_s)) if timeout_s is not None else None
        pending = [worker, cancelled] + ([timer] if timer else [])
        try:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            cancel.raise_if_cancelled()
            if timer in done:
                raise TimeoutError
            return worker.result()
        finally:
            # Cancelling a running thread's awaiter would release its slot too soon.
            if not started:
                worker.cancel()
            if timer is not None:
                timer.cancel()
            cancelled.cancel()
            cleanup = asyncio.gather(*pending, return_exceptions=True)
            self.workers.add(cleanup)
            cleanup.add_done_callback(self.workers.discard)


@dataclass(frozen=True)
class InboundImage:
    data: bytes
    media_type: str
    first_frame: bool = False


REFERENCE_ATTACHMENT_BYTES = 20 * 1024 * 1024


def image_format(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "WEBP"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    return None


def normalize_image(
    data: bytes,
    max_bytes: int,
    *,
    clean_png: bool = False,
    static_only: bool = False,
    flatten_apng: bool = False,
) -> InboundImage:
    """Run in the fetch worker. Validate pixels before publishing any inbound asset."""
    if len(data) > max_bytes:
        raise ValueError("too_large")
    fmt = image_format(data)
    if not fmt or (fmt == "GIF" and not data.endswith(b";")):
        raise ValueError("failed")

    if fmt == "PNG":
        # verify checks chunk checksums; load below checks the compressed pixels.
        with Image.open(BytesIO(data), formats=[fmt]) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("too_many_pixels" if clean_png else "failed")
            image.verify()
    with Image.open(BytesIO(data), formats=[fmt]) as image:
        first_frame = None
        index = 0
        while True:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("too_many_pixels" if clean_png else "failed")
            if index == 0:
                animated = (
                    fmt in {"GIF", "WEBP"} or (fmt == "PNG" and flatten_apng)
                ) and image.is_animated
                if static_only and animated:
                    raise ValueError("unsupported")
            image.load()
            if index == 0 and (clean_png or animated):
                with image.convert("RGBA") as first, BytesIO() as output:
                    if clean_png:
                        first.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                        first.info.clear()
                    first.save(output, format="PNG")
                    if clean_png:
                        # Even an incompressible 2048² RGBA image fits the model attachment budget.
                        assert output.tell() <= REFERENCE_ATTACHMENT_BYTES, "unexpected PNG size"
                    if not clean_png and output.tell() > max_bytes:
                        raise ValueError("too_large")
                    first_frame = output.getvalue()
            index += 1
            try:
                image.seek(index)
            except EOFError:
                break
        if first_frame is not None:
            return InboundImage(first_frame, "image/png", first_frame=animated)
    return InboundImage(data, "image/" + fmt.lower())
