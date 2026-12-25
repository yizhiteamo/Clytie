"""Select page photographs and download them through the plugin's public HTTP client."""

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin, urlsplit


@dataclass
class PageImage:
    src: str
    width: str = ""
    height: str = ""
    mime: str = ""

    def address(self, base):
        if not self.src or self.mime.lower() == "image/svg+xml":
            return None
        for dimension in (self.width, self.height):
            match = re.fullmatch(r"(\d+(?:\.\d+)?)(?:px)?", dimension.strip(), re.I)
            if match and float(match[1]) < 100:
                return None
        try:
            address = urldefrag(urljoin(base, self.src.strip())).url
            parsed = urlsplit(address)
            if parsed.scheme in {"http", "https"} and not parsed.path.lower().endswith(".svg"):
                return address
        except ValueError:
            pass
        return None


def media_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def save_image(ctx, data, skips):
    from clytie.sdk.context import ServiceUnavailable

    mime = media_type(data)
    if mime:
        try:
            return await ctx.asset_writer.put(data, mime, "web-tools")
        except ServiceUnavailable as exc:
            if exc.args == ("web_cache_full",):
                skips.append("缓存空间不足")
            elif exc.args == ("web_image_too_large",):
                skips.append("超过单图上限")
            else:
                raise
    return None


async def download_images(ctx, urls, read_deadline, skips):
    if not urls:
        return []
    started = ctx.clock.monotonic()
    deadline = min(read_deadline, started + 15)
    if deadline <= started:
        return []
    slots = asyncio.Semaphore(4)

    async def download(url):
        async with slots:
            remaining = deadline - ctx.clock.monotonic()
            if remaining <= 0:
                return None
            try:
                response = await ctx.http.request(
                    "GET",
                    url,
                    headers={
                        "User-Agent": "Clytie",
                        "Accept": "image/png, image/jpeg, image/webp, image/gif",
                    },
                    timeout_s=min(10, remaining),
                )
            except (OSError, ValueError):
                return None
            if not 200 <= response.status < 300:
                return None
            return await save_image(ctx, response.body, skips)

    tasks = [asyncio.create_task(download(url)) for url in urls]
    downloads = asyncio.gather(*tasks)
    timer = asyncio.create_task(ctx.clock.sleep(deadline - started))
    try:
        # Include queueing and asset writes in the same budget as the HTTP requests.
        await asyncio.wait((downloads, timer), return_when=asyncio.FIRST_COMPLETED)
        return [ref for task in tasks if task.done() and (ref := task.result())]
    finally:
        timer.cancel()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(timer, downloads, *tasks, return_exceptions=True)
