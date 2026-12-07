"""B12b: synthetic audio and an in-memory HTTP endpoint only."""

import asyncio
import importlib.util
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clytie.sdk import CancelToken, CredentialUnavailable, PluginUnavailable
from clytie.sdk.testing import FakeContext
from clytie.sdk.types import HttpResponse, MediaContent

SECRET = "test-secret"
WORD = "虚构转写词"
TEXT = "fictional recognition"
AUDIO = MediaContent(data=b"fictional bytes\r\n--clytie-audio-boundary", media_type="audio/wav")


async def setup(tmp_path, **config):
    path = Path(__file__).parents[1] / "plugin.py"
    spec = importlib.util.spec_from_file_location("cloud_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = FakeContext(
        config={"api_key_ref": "test_ref", **config}, root=tmp_path, permissions=["network"]
    )
    ctx.credentials = SimpleNamespace(read=AsyncMock(return_value=SECRET))
    plugin = module.Plugin()
    await plugin.start(ctx)
    return plugin.create_transcriber(), ctx


def call(transcriber, *, audio=AUDIO, language=None, cancel=None):
    return transcriber.transcribe(
        audio,
        language=language,
        max_seconds=60,
        hints=[WORD, "<bad", "second", "bad>", "bad\rword", "bad\nword"],
        cancel=cancel or CancelToken(),
    )


@pytest.mark.parametrize(
    "mime,ext,language,variant,expected",
    [
        ("audio/wav", "wav", None, None, None),
        ("audio/ogg", "ogg", "", None, None),
        ("audio/mpeg", "mp3", "zh", None, "zh-cn"),
        ("audio/wav", "wav", "zh", "zh-tw", "zh-tw"),
        ("audio/wav", "wav", "zh", "zh-hk", "zh-hk"),
        ("audio/ogg", "ogg", "en", "zh-cn", "en"),
    ],
)
async def test_multipart_privacy_and_transcript(tmp_path, mime, ext, language, variant, expected):
    tx, ctx = await setup(tmp_path, **({"zh_variant": variant} if variant else {}))
    ctx.http.response = HttpResponse(
        status=200,
        headers={},
        body=b'{"text":"  fictional recognition  ","languages":[{"code":"en"},{"code":"zh"}]}',
    )
    result = await call(tx, audio=AUDIO.model_copy(update={"media_type": mime}), language=language)
    assert (
        result.text == TEXT
        and result.language == "en"
        and result.duration_s is None
        and not result.no_speech
    )
    [(method, url, headers, body, _, _)] = ctx.http.requests
    assert method == "POST" and url == "https://api.openai.com/v1/audio/transcriptions"
    ctx.credentials.read.assert_awaited_once_with("test_ref")
    assert headers["Authorization"] == "Bearer " + SECRET
    assert SECRET.encode() not in body and b"test_ref" not in body
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body
    )
    parts = list(message.iter_parts())
    fields = [
        (p.get_param("name", header="content-disposition"), p.get_payload(decode=True))
        for p in parts
    ]
    assert sorted(fields) == sorted(
        [
            ("model", b"gpt-transcribe"),
            ("file", AUDIO.data),
            ("keywords[]", WORD.encode()),
            ("keywords[]", b"second"),
        ]
        + ([("languages[]", expected.encode())] if expected else [])
    )
    assert [value for key, value in fields if key == "keywords[]"] == [WORD.encode(), b"second"]
    [file] = [p for p in parts if p.get_filename()]
    assert file.get_filename().endswith("." + ext) and file.get_content_type() == mime
    assert not any(
        value in repr(ctx.log.entries) for value in [SECRET, WORD, TEXT, "bad", "fictional bytes"]
    )
    assert ctx.log.entries[-1][2]["filtered_keywords"] == 4


@pytest.mark.parametrize(
    "status,body",
    [
        (401, b""),
        (403, b""),
        (429, b""),
        (500, b""),
        (200, b"{"),
        (200, b"{}"),
        (200, b'{"text":123}'),
        (200, b'{"text":"ok","languages":[42]}'),
        (307, b""),
    ],
)
async def test_error_no_retry_or_leak(tmp_path, status, body):
    tx, ctx = await setup(tmp_path)
    ctx.http.response = HttpResponse(status=status, headers={}, body=body or SECRET.encode())
    with pytest.raises(PluginUnavailable if status in (401, 403) else ValueError) as error:
        await call(tx)
    assert len(ctx.http.requests) == 1
    assert all(v not in repr((ctx.log.entries, error.value)) for v in (SECRET, WORD, TEXT))


async def test_no_speech_without_languages_and_fresh_credentials(tmp_path):
    tx, ctx = await setup(tmp_path)
    for text, empty in [(b"  ", True), (b"ordinary", False)]:
        ctx.http.response = HttpResponse(status=200, headers={}, body=b'{"text":"' + text + b'"}')
        result = await call(tx)
        assert result.no_speech == empty and result.language is None
    assert ctx.credentials.read.await_count == 2


@pytest.mark.parametrize("missing", [True, False])
async def test_missing_credential_is_unavailable(tmp_path, missing):
    tx, ctx = await setup(tmp_path)
    if missing:
        del ctx.credentials
    else:
        ctx.credentials.read.side_effect = CredentialUnavailable("missing")
    with pytest.raises(PluginUnavailable) as error:
        await call(tx)
    assert error.value.code and not ctx.http.requests


async def test_timeout_and_cancellation_stop_single_request(tmp_path):
    tx, ctx = await setup(tmp_path)
    ctx.http.request = AsyncMock(side_effect=asyncio.TimeoutError)
    with pytest.raises(asyncio.TimeoutError):
        await call(tx)
    assert ctx.http.request.await_count == 1
    started = asyncio.Event()
    ended = asyncio.Event()

    async def block(*args, **kwargs):
        try:
            started.set()
            await asyncio.Future()
        finally:
            ended.set()

    ctx.http.request = AsyncMock(side_effect=block)
    token = CancelToken()
    work = asyncio.create_task(call(tx, cancel=token))
    await started.wait()
    token.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert ended.is_set() and ctx.http.request.await_count == 1
    with pytest.raises(asyncio.CancelledError):
        await call(tx, cancel=token)
    assert ctx.http.request.await_count == 1
