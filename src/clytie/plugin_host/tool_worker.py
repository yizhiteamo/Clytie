"""私有工具通道。独立解释器仅接受宿主在继承管道上发来的单个操作。"""

import asyncio
import json
import os
import sys
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

LIMIT = 64 * 1024
_current = ContextVar("worker_request")


def frame(identity, kind, value):
    data = (
        json.dumps([identity, kind, value], allow_nan=False, ensure_ascii=False) + "\n"
    ).encode()
    if len(data) > LIMIT:
        raise ValueError("oversized frame")
    return data


class Clock:
    async def sleep(self, seconds):
        if seconds == 0:
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            loop.call_soon(lambda: None if future.done() else future.set_result(None))
            return await future
        request = _current.get()
        if request.done or request.wake is not None:
            raise RuntimeError
        request.wake = asyncio.get_running_loop().create_future()
        request.sequence += 1
        request.send("sleep", [request.sequence, seconds])
        try:
            await request.wake
        finally:
            request.wake = None


class Request:
    def __init__(self, identity, output):
        from clytie.sdk import CancelToken

        self.identity, self.output = identity, output
        self.cancel = CancelToken()
        self.sequence, self.wake, self.done = 0, None, False

    def send(self, kind, value):
        self.output.write(frame(self.identity, kind, value))
        self.output.flush()

    async def run(self, state, payload):
        from clytie.plugin_host import Manifest, PluginHost
        from clytie.plugin_host.registry import assemble, validate_result
        from clytie.sdk.immutable import freeze
        from clytie.sdk.types import Denial, Plan, ToolCall

        _current.set(self)
        op = self.identity[2]
        try:
            if op == "start":
                manifest = Manifest(Path.cwd() / "plugin.json", payload)
                cls, _ = PluginHost._entry(manifest, 1)
                state.plugin = cls()
                await state.plugin.start(SimpleNamespace(clock=Clock(), config=freeze({})))
                runtime = SimpleNamespace(plugin=state.plugin, manifest=manifest, priority=0)
                state.tools = {
                    reg.key: reg.implementation for reg in assemble(runtime) if reg.point == "tool"
                }
                self.send("ok", list(state.tools))
            elif op == "stop":
                await state.plugin.stop()
                self.send("ok", None)
            else:
                name, value, context = payload
                tool, inv = state.tools[name], SimpleNamespace(**context)
                if op == "execute":
                    result = await tool.execute(Plan.model_validate(value), inv, self.cancel)
                else:
                    call = ToolCall.model_validate(value)
                    if op == "idempotency_key":
                        result = tool.idempotency_key(call, inv)
                    else:
                        result = await tool.prepare(call, inv)
                validate_result("tool", op, result)
                self.send(
                    "denied" if isinstance(result, Denial) else "ok",
                    result if isinstance(result, str) else result.model_dump(mode="json"),
                )
        except asyncio.CancelledError:
            self.send("cancelled", None)
        except Exception:
            self.send("failed", None)
        finally:
            self.done = True


def receive(stopping):
    line = sys.stdin.buffer.readline(LIMIT + 1)
    if not line and stopping:
        return None
    if not line or len(line) > LIMIT:
        os._exit(1)
    return json.loads(line)


async def serve():
    output, sys.stdout = sys.stdout.buffer, sys.stderr
    state = SimpleNamespace()
    request = None
    while True:
        message = await asyncio.to_thread(receive, request and request.identity[2] == "stop")
        if message is None:
            return
        identity, kind, value = message
        if kind == "call":
            if request and not request.done:
                raise RuntimeError
            request = Request(identity, output)
            request.task = asyncio.create_task(request.run(state, value))
        elif request and request.identity == identity and not request.done:
            if kind == "cancel":
                request.cancel.cancel(value)
                if request.wake and not request.wake.done():
                    request.wake.cancel()
            elif (
                kind == "wake"
                and request.wake
                and not request.wake.done()
                and value == request.sequence
            ):
                request.wake.set_result(None)


if __name__ == "__main__":
    # -I -S excludes environment paths, user packages and site startup hooks.
    sys.path[:0] = [str(Path(__file__).resolve().parents[2]), *sys.argv[1:]]
    asyncio.run(serve())
