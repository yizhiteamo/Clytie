"""仅在临时插件目录执行的普通工具。用同目录文件与测试同步。"""

import asyncio
import os
import threading
from pathlib import Path

from clytie.sdk.types import Plan, ToolResult

ROOT = Path(__file__).parent


def mark(stage):
    with (ROOT / stage).open("a", encoding="ascii") as stream:
        print(os.getpid(), file=stream)


def hold(signal="release"):
    while not (ROOT / signal).exists():
        threading.Event().wait(0.01)


# 即使宿主错误地加载了本包，也绝不能在测试进程中注入故障。
if int((ROOT / "host_pid").read_text(encoding="ascii")) == os.getpid():
    raise RuntimeError("unexpected host import")
mark("load")


class Plugin:
    def __init__(self):
        mark("init")

    async def start(self, ctx):
        mark("start")
        if (ROOT / "block_factory").exists():
            hold("continue_start")
        self.clock = ctx.clock

    def create_probe(self):
        mark("factory")
        if (ROOT / "block_factory").exists():
            hold()
        return self

    def idempotency_key(self, call, inv):
        mark("key")
        if call.arguments["text"] in ("key", "budget"):
            hold()
        return f"{inv.trace_id}:{call.call_id}"

    async def prepare(self, call, inv):
        mark("prepare")
        text = call.arguments["text"]
        if text in ("prepare", "budget"):
            await asyncio.Event().wait()
        if text == "wait":
            hold()
        return Plan(summary="probe", heavy=False, data={"text": text, "call_id": call.call_id})

    async def execute(self, plan, inv, cancel):
        mark("execute")
        text = plan.data["text"]
        if text == "exit":
            os._exit(7)
        if text == "sleep":
            await self.clock.sleep(2)
        if text == "cancel":
            await cancel.wait()
            (ROOT / "cancelled").write_text(cancel.reason, encoding="ascii")
            cancel.raise_if_cancelled()
        if text == "stuck":
            hold()
        return ToolResult(call_id=plan.data["call_id"], status="ok", content=text, data={})

    async def stop(self):
        mark("stop")
        if (ROOT / "block_stop").exists():
            hold()
