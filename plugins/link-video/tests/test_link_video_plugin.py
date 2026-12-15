"""The CLI is replaced completely. No executable, DNS or video required."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from clytie.sdk import CancelToken, MediaTooLarge, PluginUnavailable
from clytie.sdk.types import ProcessResult

spec = importlib.util.spec_from_file_location(
    "fictional_link", Path(__file__).parents[1] / "plugin.py"
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
URL = "https://fictional.invalid/clip"
PROXY = "http://fictional:synthetic@127.0.0.1:8080"


def result(stdout=b"", error=""):
    return ProcessResult(
        stdout=stdout, stderr=error.encode(), returncode=int(bool(error)), truncated=False
    )


class Runner:
    def __init__(self):
        self.commands = []
        self.payload = {"title": "fictional", "duration": 120, "channel": "fictional-author"}
        self.failure = ""
        self.missing = None

    async def run(self, args, *, timeout_s, inherit_env):
        assert not inherit_env
        self.commands.append(args)
        if self.missing == args[0]:
            raise FileNotFoundError
        if "--version" in args:
            return result(b"2026.10.21\n")
        if "-version" in args:
            return result()
        if self.failure:
            return result(error=self.failure)
        if "-J" in args:
            return result(json.dumps(self.payload).encode())
        Path(args[args.index("-o") + 1].replace("%(ext)s", "mp4")).write_bytes(b"fake")
        return result()


def context():
    return SimpleNamespace(
        config={},
        subprocess=Runner(),
        log=Mock(),
        state=SimpleNamespace(set=AsyncMock()),
        public_proxy=SimpleNamespace(url=lambda: PROXY),
    )


@pytest.mark.parametrize("seconds", [120, 60])
async def test_native_download_flags_and_height(tmp_path, seconds, monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda _: "mock-ffmpeg")
    ctx = context()
    p = mod.Plugin()
    await p.start(ctx)
    ctx.state.set.assert_awaited_once_with({"status": "ready", "version": "2026.10.21"})
    token = CancelToken()
    meta = await p.create_fetcher().inspect(URL, cancel=token)
    assert meta.duration_s == 120 and meta.entries == 1 and meta.uploader == "fictional-author"
    file = await p.fetch(URL, directory=tmp_path, max_seconds=seconds, max_bytes=42, cancel=token)
    assert file.name == "video.mp4" and file.size_bytes == 4
    version, ffmpeg, inspect, fetch = ctx.subprocess.commands
    assert ffmpeg == ["ffmpeg", "-version"]
    for args in (version, inspect, fetch):
        assert args[0] == "yt-dlp"
        for flag in (
            "--no-js-runtimes",
            "--no-remote-components",
            "--no-plugin-dirs",
            "--ignore-config",
            "--no-cache-dir",
            "--no-playlist",
        ):
            assert flag in args
        for flag, value in (
            ("--proxy", PROXY),
            ("--playlist-items", "1"),
            ("--downloader", "native"),
            ("--socket-timeout", "20"),
        ):
            assert args[args.index(flag) + 1] == value
        assert not any(
            word in " ".join(args)
            for word in ("cookie", "password", "username", "--netrc", "--download-sections")
        )
        for flag in ("--downloader-args", "--postprocessor-args"):
            assert args[args.index(flag) + 1] == "ffmpeg_i:-protocol_whitelist file,pipe"
    for args, height in ((inspect, 480), (fetch, 360 if seconds < 120 else 480)):
        assert args[-2:] == ["--", URL]
        selector = args[args.index("-f") + 1]
        allowed = "[protocol~='^(http|https|m3u8_native|http_dash_segments)$']"
        assert selector.count(allowed) == 6
        assert (
            selector.replace(allowed, "")
            == f"bv*[height<={height}]+ba/b[height<={height}]/wv*+ba/w"
        )
    assert "-J" in inspect and "-o" not in inspect
    for flag, value in (
        ("--max-filesize", "42"),
        ("--merge-output-format", "mp4"),
        ("--ffmpeg-location", "mock-ffmpeg"),
    ):
        assert fetch[fetch.index(flag) + 1] == value
    assert not ctx.log.mock_calls
    await p.stop()


@pytest.mark.parametrize("count,total,expected", [(1, None, 1), (2, None, 2), (1, 7, 7)])
async def test_playlist_count_from_one_result(count, total, expected):
    ctx = context()
    p = mod.Plugin()
    await p.start(ctx)
    ctx.subprocess.payload = {
        "webpage_url": URL,
        "entries": [ctx.subprocess.payload] * count,
        "playlist_count": total,
    }
    meta = await p.inspect(URL, cancel=CancelToken())
    assert (
        meta.entries == expected and meta.title == "fictional" and len(ctx.subprocess.commands) == 3
    )


@pytest.mark.parametrize(
    "error,code",
    [
        ("ERROR: Unsupported URL: https://fictional.invalid", "no_video"),
        ("ERROR: No video formats found", "no_video"),
        ("ERROR: Please sign in to confirm your age", "needs_login"),
        ("ERROR: members-only video", "needs_login"),
        ("ERROR: Please verify you are human", "needs_login"),
        ("ERROR: This video is live", "live"),
        ("ERROR: This video is not available in your country", "restricted"),
        ("ERROR: copyright restriction", "restricted"),
        ("Tunnel connection failed: 403 Refused", "rejected"),
        ("ERROR: HTTP Error 403: Refused", "rejected"),
        ("ERROR: HTTP Error 403: Forbidden", "failed"),
        ("ERROR: requires an external downloader", "failed"),
        ("ERROR: Requested format is not available", "failed"),
        ("unknown fictional error", "failed"),
    ],
)
async def test_error_mapping(error, code):
    ctx = context()
    p = mod.Plugin()
    await p.start(ctx)
    ctx.subprocess.failure = error
    with pytest.raises(ValueError, match="^" + code + "$"):
        await p.inspect(URL, cancel=CancelToken())
    ctx.log.warning.assert_called_once_with(
        "link_video.inspect_failed", site="fictional.invalid", reason=code
    )


@pytest.mark.parametrize("method", ["inspect", "fetch"])
async def test_failure_log_only_reports_site_and_reason(tmp_path, method):
    ctx = context()
    p = mod.Plugin()
    await p.start(ctx)
    url = URL + "?fictional=query#fragment"
    ctx.subprocess.failure = f"Tunnel connection failed: 403 Refused {url} fake-title fake-author"
    options = dict(directory=tmp_path, max_seconds=10, max_bytes=42) if method == "fetch" else {}
    with pytest.raises(ValueError, match="^rejected$"):
        await getattr(p, method)(url, cancel=CancelToken(), **options)
    assert len(ctx.log.mock_calls) == 1
    ctx.log.warning.assert_called_once_with(
        f"link_video.{method}_failed", site="fictional.invalid", reason="rejected"
    )


async def test_reject_other_protocols_and_oversize(tmp_path):
    ctx = context()
    p = mod.Plugin()
    await p.start(ctx)
    ctx.subprocess.payload["formats"] = [{"protocol": "rtmp"}, {"protocol": "m3u8"}]
    with pytest.raises(ValueError, match="failed"):
        await p.inspect(URL, cancel=CancelToken())
    ctx.log.warning.assert_called_once_with(
        "link_video.inspect_failed", site="fictional.invalid", reason="failed"
    )
    ctx.log.reset_mock()
    ctx.subprocess.failure = "ERROR: file is larger than max-filesize"
    with pytest.raises(MediaTooLarge):
        await p.fetch(URL, directory=tmp_path, max_seconds=10, max_bytes=2, cancel=CancelToken())
    ctx.log.warning.assert_called_once_with(
        "link_video.fetch_failed", site="fictional.invalid", reason="too_large"
    )


@pytest.mark.parametrize("exe", ["yt-dlp", "ffmpeg"])
async def test_missing_program(exe):
    ctx = context()
    ctx.subprocess.missing = exe
    with pytest.raises(PluginUnavailable) as exc:
        await mod.Plugin().start(ctx)
    assert exc.value.code == "unavailable"
    assert ctx.state.set.await_args.args[0]["detail"] == "找不到 " + exe


async def test_cancel_reaps_process():
    ctx = context()
    p = mod.Plugin()
    await p.start(ctx)
    entered, dead = asyncio.Event(), asyncio.Event()

    async def wait(*args, **options):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            dead.set()

    ctx.subprocess.run = wait
    token = CancelToken()
    job = asyncio.create_task(p.inspect(URL, cancel=token))
    await entered.wait()
    token.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert dead.is_set()
    assert not ctx.log.mock_calls
