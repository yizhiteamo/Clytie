"""只在通道层注入错配数据。真实卡死、取消和回收由进程用例验证。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from clytie.plugin_host.isolated import IsolatedPackage, ToolFailure
from clytie.plugin_host.support import HostLog
from clytie.plugin_host.tool_worker import frame
from clytie.sdk.testing import MockClock

from .test_isolated_tools import wait_for


@pytest.mark.parametrize("wrong", ["run", "replayed", "operation", "call", "result"])
async def test_wrong_reply_retires_channel_without_completing_next_call(wrong):
    runtime = SimpleNamespace(status="active", manifest=SimpleNamespace(id="test-tool"))
    worker = IsolatedPackage(runtime, MockClock(), HostLog())
    incoming, requests = asyncio.Queue(1), []

    async def write(message):
        identity, kind, _ = json.loads(message)
        assert kind == "call"
        result = dict(call_id="same", status="ok", content="first", data={})
        if requests:
            if wrong == "result":
                result["call_id"] = "another"
            elif wrong == "replayed":
                identity = requests[0]
            else:
                identity[{"run": 0, "operation": 2, "call": 3}[wrong]] = "other"
        requests.append(identity)
        incoming.put_nowait(frame(identity, "ok", result))

    async def reap(**kwargs):
        await incoming.put(None)

    worker.process = SimpleNamespace(worker_line=incoming.get, write=write, reap_worker=reap)
    worker.reader = asyncio.create_task(worker._listen())
    try:
        first = await worker.request("execute", "same", {})
        assert first.content == "first"
        second = asyncio.create_task(worker.request("execute", "same", {}))
        await wait_for(second.done)
        with pytest.raises(ToolFailure):
            await second
        assert runtime.status != "active" and not worker.busy
        with pytest.raises(ToolFailure):
            await worker.request("execute", "same", {})
        assert len(requests) == 2
    finally:
        await worker.stop()
