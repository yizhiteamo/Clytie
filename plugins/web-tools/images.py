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


async def download_images(ctx, urls):
    if not urls:
        return []
    deadline = ctx.clock.monotonic() + 15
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
            mime = media_type(response.body)
            if mime:
                return await ctx.asset_writer.put(response.body, mime, "web-tools")
            return None

    tasks = [asyncio.create_task(download(url)) for url in urls]
    try:
        return [ref for ref in await asyncio.gather(*tasks) if ref]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
