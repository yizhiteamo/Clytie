import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from clytie.sdk import AudioTooLong, CancelToken, PluginUnavailable
from clytie.sdk.testing import FakeContext
from clytie.sdk.types import MediaContent


class Process:
    def __init__(self):
        self.lines = asyncio.Queue()
        self.writes = []
        self.returncode = None

    async def read_line(self, cancel):
        cancel.raise_if_cancelled()
        return await self.lines.get()

    async def write(self, data):
        self.writes.append(data)

    async def stop(self, timeout_s=5):
        self.returncode = 0
        self.lines.put_nowait(None)

    def send(self, **values):
        self.lines.put_nowait(json.dumps(values).encode() + b"\n")


class Processes:
    def __init__(self):
        self.handles = []

    async def start(self, args, *, max_line_bytes):
        assert args[:2] == [sys.executable, "-I"]
        assert Path(args[2]).name == "worker.py" and Path(args[3]).name == "test-model"
        assert max_line_bytes <= 32 * 1024
        worker = Process()
        self.handles.append(worker)
        return worker


@pytest.fixture
def instance(tmp_path):
    path = Path(__file__).parents[1]
    spec = importlib.util.spec_from_file_location(
        "test_local_whisper_plugin", path / "plugin.py", submodule_search_locations=[str(path)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    ctx = FakeContext(plugin_id="local-whisper", root=tmp_path, config={"model": "test-model"})
    ctx.subprocess = Processes()
    model = ctx.storage.path / "models" / "test-model"
    model.mkdir(parents=True)
    for filename in ("model.bin", "tokenizer.json", "vocabulary.json", "config.json"):
        (model / filename).write_bytes(b"fixture")
    return ctx, module.Plugin()


def listen(plugin, data=b"sample", token=None, **kwargs):
    return plugin.create_transcriber().transcribe(
        MediaContent(data=data, media_type="audio/wav"),
        language="zh",
        max_seconds=3,
        cancel=token or CancelToken(),
        **kwargs,
    )


async def test_plugin_reports_missing_model_before_starting_worker(instance):
    ctx, plugin = instance
    ctx.config = {"model": "不存在的模型"}
    with pytest.raises(PluginUnavailable) as unavailable:
        await plugin.start(ctx)
    assert unavailable.value.code == "model_missing"
    assert not ctx.subprocess.handles


async def test_start_returns_while_preloading_and_missing_dependency_is_immediate(instance):
    ctx, plugin = instance
    await plugin.start(ctx)
    worker = ctx.subprocess.handles[0]
    try:
        with pytest.raises(PluginUnavailable) as loading:
            await listen(plugin)
        assert loading.value.code == "loading" and not worker.writes
        worker.send(error="dependency_missing")
        await ctx.clock.drain()
        for _ in range(2):
            with pytest.raises(PluginUnavailable) as unavailable:
                await listen(plugin)
            assert unavailable.value.code == "dependency_missing"
        assert ctx.state.snapshot.states["local-whisper"]["status"] == "dependency_missing"
        assert len(ctx.subprocess.handles) == 1
    finally:
        await plugin.stop()


async def test_one_request_at_a_time_crash_restarts_next_request_and_safe_log(instance):
    ctx, plugin = instance
    await plugin.start(ctx)
    worker = ctx.subprocess.handles[0]
    worker.send(ready=True, device="cpu")
    await ctx.clock.drain()
    try:
        first = asyncio.create_task(listen(plugin, b"first", hints=["虚构词甲"]))
        second = asyncio.create_task(listen(plugin, b"second"))
        await ctx.clock.drain()
        assert len(worker.writes) == 2 and worker.writes[1] == b"first"
        assert json.loads(worker.writes[0]) == {
            "size": 5,
            "language": "zh",
            "max_seconds": 3,
            "hints": ["虚构词甲"],
        }
        worker.send(result={"text": "fictional-transcript-marker", "duration_s": 2.0})
        assert (await first).text == "fictional-transcript-marker"
        await ctx.clock.drain()
        assert worker.writes[3] == b"second"
        worker.returncode = 1
        worker.lines.put_nowait(None)
        with pytest.raises(RuntimeError, match="^transcription_failed$"):
            await second
        await ctx.clock.drain()
        assert len(ctx.subprocess.handles) == 2
        replacement = ctx.subprocess.handles[1]
        replacement.send(ready=True, device="cpu")
        await ctx.clock.drain()
        replacement.send(result={"text": "fictional replacement", "duration_s": 1.0})
        assert (await listen(plugin)).text == "fictional replacement"
        replacement.send(error="too_long", duration_s=7.0)
        with pytest.raises(AudioTooLong) as over:
            await listen(plugin)
        assert over.value.duration_s == 7.0
        replacement.send(result={"text": "", "no_speech": True, "duration_s": 1.0})
        assert (await listen(plugin)).no_speech
        assert len(ctx.subprocess.handles) == 2
        assert "fictional-transcript-marker" not in repr(ctx.log.entries)
    finally:
        await plugin.stop()
    assert all(w.returncode is not None for w in ctx.subprocess.handles)


async def test_cancelled_request_cannot_contaminate_next_reply(instance):
    ctx, plugin = instance
    await plugin.start(ctx)
    worker = ctx.subprocess.handles[0]
    worker.send(ready=True, device="cpu")
    await ctx.clock.drain()
    token = CancelToken()
    running = asyncio.create_task(listen(plugin, token=token))
    await ctx.clock.drain()
    token.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await ctx.clock.drain()
    assert worker.returncode is not None and len(ctx.subprocess.handles) == 2
    with pytest.raises(PluginUnavailable) as loading:
        await listen(plugin)
    assert loading.value.code == "loading"
    replacement = ctx.subprocess.handles[1]
    replacement.send(ready=True, device="cpu")
    await ctx.clock.drain()
    worker.send(result={"text": "fictional stale result"})
    replacement.send(result={"text": "fictional new result"})
    assert (await listen(plugin)).text == "fictional new result"
    await plugin.stop()


@pytest.mark.parametrize("error", [None, "dependency_missing", "model_unavailable"])
async def test_loading_exit_waits_for_request_to_restart(instance, error):
    ctx, plugin = instance
    await plugin.start(ctx)
    try:
        worker = ctx.subprocess.handles[0]
        if error:
            worker.send(error=error)
        worker.returncode = 1
        worker.lines.put_nowait(None)
        await ctx.clock.drain()
        assert len(ctx.subprocess.handles) == 1
        assert ctx.state.snapshot.states["local-whisper"]["status"] == (error or "worker_exited")
        with pytest.raises(PluginUnavailable):
            await listen(plugin)
        await ctx.clock.drain()
        assert len(ctx.subprocess.handles) == 2
    finally:
        await plugin.stop()


async def test_ready_worker_exits_while_idle_and_stop_does_not_restart(instance):
    ctx, plugin = instance
    await plugin.start(ctx)
    try:
        first = ctx.subprocess.handles[0]
        first.send(ready=True, device="cpu")
        await ctx.clock.drain()
        first.returncode = 1
        first.lines.put_nowait(None)
        await ctx.clock.drain()
        assert len(ctx.subprocess.handles) == 2
        second = ctx.subprocess.handles[1]
        second.send(ready=True, device="cpu")
        await ctx.clock.drain()
    finally:
        await plugin.stop()
    await ctx.clock.drain()
    assert len(ctx.subprocess.handles) == 2
    assert all(worker.returncode is not None for worker in ctx.subprocess.handles)


def test_voice_sdk_and_plugin_versions():
    from clytie.sdk import __version__

    manifest = json.loads((Path(__file__).parents[1] / "plugin.json").read_text(encoding="utf-8"))
    assert __version__ == "0.27.0"
    assert manifest["version"] == "0.2.0"
    assert manifest["requires"]["sdk"] == ">=0.26,<0.28"
