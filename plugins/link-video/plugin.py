"""Download only public links, through the host proxy and yt-dlp's native downloader."""

import asyncio
import json
import math
import re
import shutil
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from clytie.sdk import FetchedVideo, LinkVideoInfo, MediaTooLarge, PluginUnavailable

PROTOCOLS = ("http", "https", "m3u8_native", "http_dash_segments")
# A bare HTTP 403 may also come from the website. Only attribute explicit proxy refusals.
ERRORS = (
    (
        "rejected",
        ("tunnel connection failed: 403", "proxy error: 403", "403 refused", "403: refused"),
    ),
    (
        "failed",
        (
            "external downloader",
            "requested format is not available",
            "requires ffmpeg",
            "unsupported protocol",
        ),
    ),
    (
        "restricted",
        (
            "not available in your country",
            "geo-restricted",
            "region restriction",
            "copyright",
            "geo restricted",
        ),
    ),
    (
        "needs_login",
        (
            "login required",
            "log in",
            "sign in",
            "confirm your age",
            "age-restricted",
            "age verification",
            "private video",
            "members-only",
            "captcha",
            "not a bot",
            "verify you are human",
            "use --cookies",
        ),
    ),
    ("live", ("is live", "livestream", "live stream")),
    ("no_video", ("unsupported url", "no video", "no media found", "does not contain a video")),
)
MEDIA = {
    "mp4": "video/mp4",
    "mkv": "video/x-matroska",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "flv": "video/x-flv",
    "ts": "video/mp2t",
}


def check(result, *, downloading):
    error = result.stderr.decode("utf-8", "replace").lower()
    if downloading:
        error += result.stdout.decode("utf-8", "replace").lower()
    if "max-filesize" in error or "larger than max" in error or "file is too large" in error:
        raise MediaTooLarge()
    if result.truncated:
        raise ValueError("failed")
    if result.returncode:
        for reason, markers in ERRORS:
            if any(m in error for m in markers):
                raise ValueError(reason)
        raise ValueError("failed")


def format_selector(height):
    allowed = "[protocol~='^(" + "|".join(PROTOCOLS) + ")$']"
    limit = f"[height<={height}]"
    return f"bv*{limit}{allowed}+ba{allowed}/b{limit}{allowed}/wv*{allowed}+ba{allowed}/w{allowed}"


def metadata(payload, url):
    items = payload.get("entries")
    if items == []:
        raise ValueError("no_video")
    item = items[0] if items else payload
    if not item:
        raise ValueError("failed")
    total = next(
        (
            n
            for n in (
                payload.get("playlist_count"),
                item.get("playlist_count"),
                payload.get("n_entries"),
                item.get("n_entries"),
            )
            if type(n) is int and n > 0
        ),
        len(items or ()) or 1,
    )
    live = item.get("is_live") is True or item.get("live_status") == "is_live"
    formats = item.get("formats") or ([item] if item.get("protocol") else [])
    if not live and formats and not any(f.get("protocol") in PROTOCOLS for f in formats):
        raise ValueError("failed")
    duration = item.get("duration")
    if not isinstance(duration, (float, int)) or not math.isfinite(duration) or duration <= 0:
        duration = None

    def label(value, limit):
        return " ".join(value.split())[:limit] or None if isinstance(value, str) else None

    return LinkVideoInfo(
        url=payload.get("webpage_url") or item.get("webpage_url") or url,
        title=label(item.get("title"), 100),
        uploader=label(item.get("uploader") or item.get("channel"), 50),
        duration_s=duration,
        is_live=live,
        entries=total,
    )


def log_failure(method):
    @wraps(method)
    async def logged(self, url, **kwargs):
        try:
            return await method(self, url, **kwargs)
        except Exception as exc:
            # Never pass through subprocess output, arbitrary exceptions or the full URL.
            reason = "failed"
            if isinstance(exc, MediaTooLarge):
                reason = "too_large"
            elif isinstance(exc, ValueError) and any(exc.args == (code,) for code, _ in ERRORS):
                reason = exc.args[0]
            try:
                site = urlsplit(url).hostname
            except ValueError:
                site = None
            self.ctx.log.warning(f"link_video.{method.__name__}_failed", site=site, reason=reason)
            raise

    return logged


class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        self.exe = ctx.config.get("yt_dlp", "yt-dlp")
        self.ffmpeg = ctx.config.get("ffmpeg", "ffmpeg")
        self.last = None
        for program, flag, name in (
            (self.exe, "--version", "yt-dlp"),
            (self.ffmpeg, "-version", "ffmpeg"),
        ):
            try:
                args = self._base() if name == "yt-dlp" else [program]
                result = await ctx.subprocess.run([*args, flag], timeout_s=4, inherit_env=False)
                if result.returncode or result.truncated:
                    raise ValueError
                if name == "yt-dlp":
                    version = result.stdout.decode().strip()
                    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+(?:[-+._a-zA-Z0-9]*)", version):
                        raise ValueError
            except Exception:
                await ctx.state.set(
                    {
                        "status": "unavailable",
                        "reason": name.replace("-", "_") + "_unavailable",
                        "detail": "找不到 " + name,
                    }
                )
                raise PluginUnavailable("unavailable") from None
        await ctx.state.set({"status": "ready", "version": version})

    def create_fetcher(self):
        return self

    async def stop(self):
        self.last = None

    def _base(self):
        # Refuse protocol fallback to a networked ffmpeg, including native HLS hand-offs.
        return [
            self.exe,
            "--ignore-config",
            "--no-cache-dir",
            "--no-playlist",
            "--playlist-items",
            "1",
            "--no-plugin-dirs",
            "--no-remote-components",
            "--no-js-runtimes",
            "--proxy",
            self.ctx.public_proxy.url(),
            "--socket-timeout",
            str(self.ctx.config.get("socket_timeout_s", 20)),
            "--downloader",
            "native",
            "--no-progress",
            "--encoding",
            "utf-8",
            "--downloader-args",
            "ffmpeg_i:-protocol_whitelist file,pipe",
            "--postprocessor-args",
            "ffmpeg_i:-protocol_whitelist file,pipe",
        ]

    async def _run(self, url, args, cancel):
        cancel.raise_if_cancelled()
        if urlsplit(url).scheme not in ("https", "http"):
            raise ValueError("rejected")
        command = [*self._base(), *args, "--", url]
        proc = asyncio.create_task(
            self.ctx.subprocess.run(command, timeout_s=3600, inherit_env=False)
        )
        stop = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait([proc, stop], return_when=asyncio.FIRST_COMPLETED)
            cancel.raise_if_cancelled()
            result = await proc
        except Exception:
            raise ValueError("failed") from None
        finally:
            for task in (proc, stop):
                task.cancel()
            await asyncio.gather(proc, stop, return_exceptions=True)
        check(result, downloading="-J" not in args)
        return result.stdout

    @log_failure
    async def inspect(self, url, *, cancel):
        self.last = None
        height = self.ctx.config.get("max_height", 480)
        output = await self._run(url, ["-J", "-f", format_selector(height)], cancel)
        try:
            payload = json.loads(output)
            info = metadata(payload, url)
        except Exception as exc:
            raise ValueError("no_video" if str(exc) == "no_video" else "failed") from None
        self.last = (url, info.duration_s)
        return info

    @log_failure
    async def fetch(self, url, *, directory, max_seconds, max_bytes, cancel):
        height = self.ctx.config.get("max_height", 480)
        if self.last and self.last[0] == url and (self.last[1] or 0) > max_seconds:
            height = 360
        self.last = None
        target = str(directory).replace("%", "%%")
        await self._run(
            url,
            [
                "-f",
                format_selector(height),
                "--max-filesize",
                str(max_bytes),
                "--merge-output-format",
                "mp4",
                "--ffmpeg-location",
                shutil.which(self.ffmpeg) or self.ffmpeg,
                "-o",
                str(Path(target) / "video.%(ext)s"),
            ],
            cancel,
        )
        try:
            [path] = [p for p in directory.iterdir() if p.stem == "video" and p.suffix[1:] in MEDIA]
            size = path.lstat().st_size
        except (ValueError, OSError):
            raise ValueError("failed") from None
        if size > max_bytes:
            raise MediaTooLarge()
        return FetchedVideo(name=path.name, media_type=MEDIA[path.suffix[1:]], size_bytes=size)
