"""Link provenance and single-use files for core_watch_video."""

import os
import re
import stat
from pathlib import PureWindowsPath
from urllib.parse import urlsplit

from clytie.plugin_host.snapshots import contained
from clytie.sdk import MediaTooLarge, PluginUnavailable
from clytie.sdk.types import VideoFile

URL = re.compile(r"""(?i)(?<![A-Za-z0-9_])https?://[^\s<>"'“”‘’【】\[\]，。！？；、（）]+""")
PUNCTUATION = ".,;:!?。，、！？；：…）】》」』”’"


def normalize(text):
    url = text.strip().rstrip(PUNCTUATION)
    if url.endswith(")"):
        excess = max(0, url.count(")") - url.count("("))
        url = url[: max(len(url.rstrip(")")), len(url) - excess)]
    if len(url) > 2000 or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None:
            return url
    except ValueError:
        pass
    return None


def urls(text, limit=None):
    """A cut through a URL must not authorize a different, shorter URL."""
    found = set()
    for match in URL.finditer(text):
        if limit is not None and match.start() >= limit:
            break
        url = normalize(match.group())
        if url and (limit is None or match.start() + len(url) <= limit):
            found.add(url)
    return found


def material_urls(material):
    values = [material.url] if material.url else [item.url for item in material.sources or ()]
    return {url for value in values if (url := normalize(value))}


def checked_file(directory, result, maximum):
    name = result.name
    win = PureWindowsPath(name)
    if not name or win.name != name or name in {".", ".."} or ":" in name or win.is_reserved():
        raise ValueError("name")
    contained(directory.parent, directory)
    path = contained(directory, directory / name)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not info.st_size
        or info.st_size != result.size_bytes
        or info.st_size > maximum
    ):
        raise ValueError("file")
    path.chmod(stat.S_IREAD)
    return VideoFile(path=path, media_type=result.media_type, size_bytes=info.st_size)


def clean(directory):
    """Delete only direct files. Never traverse child directories or reparse points."""
    try:
        contained(directory.parent, directory)
        for entry in directory.iterdir():
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode):
                entry.unlink()
            elif stat.S_ISREG(info.st_mode):
                contained(directory, entry)
                if os.name == "nt" and info.st_nlink == 1 and not info.st_mode & stat.S_IWRITE:
                    entry.chmod(stat.S_IWRITE)
                entry.unlink()
        directory.rmdir()
    except (OSError, ValueError):
        return False
    return True


async def download(view, directory, url, seconds, maximum, cancel):
    agent = view.agent

    async def invoke(method, *options):
        cancel.raise_if_cancelled()
        return await agent.host.invoke(
            agent.cid,
            view.service.fetcher,
            "video_fetcher",
            "video_fetcher",
            url,
            cancel,
            *options,
            method=method,
        )

    started = agent.clock.monotonic()
    try:
        meta = await invoke("inspect")
        if meta.is_live:
            return "live"
        if not normalize(meta.url):
            return "fetch_failed"
        view.link_info = meta
        if meta.duration_s is not None:
            seconds = min(seconds, meta.duration_s)
        directory.mkdir()
        view.download_created = True
        result = await invoke("fetch", directory, seconds, maximum)
        cancel.raise_if_cancelled()
        video = checked_file(directory, result, maximum)
        view.fetched_bytes = video.size_bytes
    except PluginUnavailable:
        return "fetcher_unavailable"
    except MediaTooLarge:
        return "too_large"
    except ValueError as exc:
        return (
            str(exc)
            if str(exc) in {"no_video", "needs_login", "live", "restricted"}
            else "fetch_failed"
        )
    except Exception:
        return "fetch_failed"
    finally:
        view.fetch_s = agent.clock.monotonic() - started
    return await view.read_file(video, seconds, cancel)
