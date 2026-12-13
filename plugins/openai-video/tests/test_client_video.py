"""Fictional frames, sound, processes and client-executed calls only."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clytie.sdk import CancelToken, PluginUnavailable, VideoFile
from clytie.sdk.types import HttpResponse, ProcessResult


def reader():
    spec = importlib.util.spec_from_file_location(
        "fictional_reader", Path(__file__).parents[1] / "plugin.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin()


ANSWER = {"type": "message", "content": [{"type": "output_text", "text": "0:01 fictional answer"}]}
META = {"type": "video_metadata_call"}
FRAMES = {
    "type": "video_read_call",
    "modalities": ["frames", "audio"],
    "frames": {"fps": 2, "size": {"width": 640, "height": 360}},
    "start_seconds": 1,
    "end_seconds": 11,
}
PROBE = {
    "format": {"duration": "200"},
    "streams": [
        {"codec_type": "video", "width": 800, "height": 600, "avg_frame_rate": "30/1"},
        {"codec_type": "audio"},
    ],
}


class Backend:
    def __init__(self, *outputs):
        self.requests = []
        self.commands = []
        self.outputs = iter(outputs)
        self.config = {"api_key_ref": "fictional"}
        self.credentials = SimpleNamespace(read=AsyncMock(return_value="fictional"))
        self.state = SimpleNamespace(set=AsyncMock())
        self.http = self.subprocess = self

    async def run(self, args, **kwargs):
        self.commands.append(args)
        if args[1] == "-version":
            raw = b"synthetic"
        elif args[0] == "ffprobe":
            raw = json.dumps(PROBE).encode()
        elif "-vn" in args:
            raw = b"RIFFfictional"
        else:
            raw = b"\xff\xd8synthetic\xff\xd9" * int(args[args.index("-frames:v") + 1])
        return ProcessResult(returncode=0, stdout=raw, stderr=b"", truncated=False)

    async def request(self, method, url, **kwargs):
        payload = json.loads(kwargs["body"])
        self.requests.append(payload)
        ref = payload["input"][0]["content"][1]
        result = []
        for i, x in enumerate(next(self.outputs)):
            result.append(
                dict(x, call_id=str(i), video_id=ref["video_id"], execution="client")
                if x["type"].endswith("_call")
                else x
            )
        usage = {
            "input_tokens": 4,
            "output_tokens": 2,
            "input_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 2},
        }
        return HttpResponse(
            status=200, body=json.dumps({"output": result, "usage": usage}).encode(), headers={}
        )


async def perform(tmp_path, backend, seconds=3):
    p = reader()
    await p.start(backend)
    video = VideoFile(path=tmp_path / "fictional.video", size_bytes=123, media_type="video/mp4")
    cancel = CancelToken()
    info = await p.probe(video, cancel=cancel)
    assert info.duration_s == 200 and info.has_audio
    return await p.read(video, question="fictional question", max_seconds=seconds, cancel=cancel)


async def test_client_metadata_frames_audio_and_usage(tmp_path):
    reasoning = {"type": "reasoning", "encrypted_content": "synthetic"}
    b = Backend([reasoning, META], [FRAMES], [ANSWER])
    value = await perform(tmp_path, b)
    assert value.rounds == 3 and value.frames == 4 and value.watched_s == 3
    assert value.usage.model_dump() == dict(
        input_tokens=12, output_tokens=6, cached_input_tokens=3, cache_write_input_tokens=6
    )
    first, second, last = b.requests
    assert first["store"] is False and first["include"] == ["reasoning.encrypted_content"]
    assert first["tools"] == [{"type": "video_read", "execution": "client"}]
    assert first["input"][0]["content"][1]["type"] == "input_video_reference"
    assert second["input"][1] == reasoning
    assert second["input"][-1]["type"] == "video_metadata_call_output"
    assert "status" not in second["input"][-1]
    assert second["input"][-1]["output"] == dict(
        duration_seconds=3, width=800, height=600, source_fps=30, has_audio=True
    )
    assert last["input"][: len(second["input"])] == second["input"]
    media = last["input"][-1]
    assert media["type"] == "video_read_call_output" and media["execution"] == "client"
    assert media["status"] == "completed"
    assert [x["timestamp_seconds"] for x in media["output"]["frames"]] == [1, 1.5, 2, 2.5]
    assert media["output"]["frames"][0]["image_url"].startswith("data:image/jpeg;base64,")
    assert media["output"]["audio"]["start_seconds"] == 1 and media["output"]["audio"][
        "audio_url"
    ].startswith("data:audio/wav;base64,")
    frames, audio = b.commands[-2:]
    for args in (frames, audio):
        assert args[args.index("-ss") + 1] == "1.0" and args[args.index("-t") + 1] == "2.0"
        assert args[-1] == "pipe:1"
    assert "fps=2.0,scale=640:360" in frames
    assert audio[audio.index("-ac") + 1] == "1" and audio[audio.index("-ar") + 1] == str(16_000)


async def test_unavailable_and_unknown_items(tmp_path):
    backend = Backend([{"type": "unexpected"}])
    with pytest.raises(ValueError, match="^model_error$"):
        await perform(tmp_path, backend)
    backend.run = AsyncMock(side_effect=OSError)
    with pytest.raises(PluginUnavailable) as error:
        await reader().start(backend)
    assert error.value.code == "unavailable"
    backend.state.set.assert_awaited_with(
        {"status": "unavailable", "reason": "ffmpeg_unavailable", "detail": "找不到 ffmpeg"}
    )


@pytest.mark.parametrize(
    "frames", [{"fps": 61}, {"fps": 1, "size": {"width": 1281, "height": 100}}]
)
async def test_read_cap_no_extraction(tmp_path, frames):
    b = Backend([dict(FRAMES, frames=frames)], [ANSWER])
    await perform(tmp_path, b)
    assert len(b.commands) == 3
    assert "一次要的画面太多" in b.requests[-1]["input"][-1]["output"]


@pytest.mark.parametrize("answer", [True, False])
async def test_round_cap_one_last_response(tmp_path, answer):
    b = Backend(*[[META]] * 12, [ANSWER if answer else META])
    if answer:
        assert (await perform(tmp_path, b)).rounds == 13
    else:
        with pytest.raises(ValueError, match="model_error"):
            await perform(tmp_path, b)
    assert len(b.requests) == 13
    assert "已经到达" in b.requests[-1]["input"][-1]["output"]


async def test_frame_cap_no_more_extraction(tmp_path):
    call = dict(FRAMES, frames={"fps": 12})
    b = Backend([call] * 11, [ANSWER])
    result = await perform(tmp_path, b, 60)
    assert result.frames == 1200 and result.rounds == 2
    assert len(b.commands) == 23 and "已经到达" in b.requests[-1]["input"][-1]["output"]
