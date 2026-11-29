import base64
import importlib.util
from pathlib import Path

import pytest

from clytie.sdk import MediaTooLarge


@pytest.fixture
def audio():
    path = Path(__file__).parents[1] / "audio.py"
    spec = importlib.util.spec_from_file_location("onebot_record_tests", path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "https://example.invalid/old",
        "{}",
        "[]",
        '{"file": []}',
        '{"file": "https://example.invalid/old"}',
        '{"url": "https://example.invalid/old"}',
    ],
)
def test_qq_record_invalid_reference(audio, raw):
    with pytest.raises(ValueError, match="^unsupported$"):
        audio.record_file(raw)


@pytest.mark.parametrize(
    "content,mime",
    [
        (b"ID3\x04\x00\x00\x00\x00\x00\x01x\xff\xfb\x90\x00", "audio/mpeg"),
        (b"\xff\xfb\x90\x00sample", "audio/mpeg"),
        (b"OggSsample", "audio/ogg"),
        (b"RIFF0000WAVEdata", "audio/wav"),
    ],
)
def test_qq_record_accepts_only_base64_and_sniffs_content(audio, content, mime):
    result = {
        "status": "ok",
        "data": {
            "url": "https://example.invalid/no",
            "file": "fictional-path",
            "base64": base64.b64encode(content).decode(),
        },
    }
    value = audio.record_content(result, len(content))
    assert value.data == content and value.media_type == mime
    with pytest.raises(MediaTooLarge):
        audio.record_content(result, len(content) - 1)


@pytest.mark.parametrize(
    "response",
    [
        None,
        {"status": "failed", "data": {"base64": "SUQz"}},
        {"status": "ok", "data": {"file": "fictional-path", "url": "https://example.invalid/no"}},
        {"status": "ok", "data": {"base64": ""}},
        {"status": "ok", "data": {"base64": "@"}},
        {"status": "ok", "data": {"base64": "5a2X"}},
    ],
)
def test_qq_record_rejects_malformed_or_oversized_content(audio, response):
    with pytest.raises(ValueError, match="^failed$"):
        audio.record_content(response, 8)


@pytest.mark.parametrize("header", [b"ID3sample", b"\xff\xe0\x90\x00", b"\xff\xfb\xfc\x00"])
def test_qq_record_rejects_invalid_mp3_headers(audio, header):
    response = {"status": "ok", "data": {"base64": base64.b64encode(header).decode()}}
    with pytest.raises(ValueError, match="^failed$"):
        audio.record_content(response, 72)
