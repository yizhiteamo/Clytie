"""私有工具通道。独立解释器仅接受宿主在继承管道上发来的单个操作。"""

import asyncio
import json
import os
import sys
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    # -I -S excludes environment paths, user packages and site startup hooks.
    sys.path[:0] = [str(Path(__file__).resolve().parents[2]), *sys.argv[1:]]

from clytie.plugin_host.exchange import LIMIT, Exchange, frame
from clytie.sdk import CancelToken, CredentialUnavailable
from clytie.sdk.types import HttpResponse

_current = ContextVar("worker_request")


class Clock:
    def update(self, stamp):
        now, ticks = stamp
        if ticks >= getattr(self, "_ticks", ticks):
            self._now, self._ticks = datetime.fromisoformat(now), ticks

    def now(self):
        return self._now

    def monotonic(self):
        return self._ticks

    async def sleep_until(self, dt):
        await self.sleep(max(0, (dt - self.now()).total_seconds()))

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


class Credentials:
    async def read(self, ref):
        return await _current.get().ask("credential", ref)


class Http:
    async def request(self, method, url, *, body=None, **options):
        request = _current.get()
        # 等待发送锁时，其他回调可能推进可见时钟。先固定本次预算的起点。
        sampled_at = request.state.clock.monotonic()
        response = await request.ask(
            "http",
            [method, url, body.decode("latin1") if body is not None else None],
            [sampled_at, options],
        )
        # 独立 POST 的回传和解包不占用后续页面的预算。跳转仍沿用原页起点。
        if method == "POST" and "timeout_s" not in options and not request.cancel.cancelled:
            await request.ask("clock", None)
        return response


class Request:
    def __init__(self, identity, output, state):
        self.identity, self.output, self.state = identity, output, state
        self.cancel = CancelToken()
        self.sequence, self.wake, self.done = 0, None, False
        self.callbacks = {}
        self.sending = asyncio.Lock()
        self.active = set()

    def send(self, kind, value):
        self.write(frame(self.identity, kind, value))

    def write(self, message):
        self.output.write(message)
        self.output.flush()

    async def ask(self, kind, data, control=None):
        current = asyncio.current_task()
        self.active.add(current)
        try:
            error, info = await self._exchange(kind, data, control)
        except (ValueError, OSError) as exc:
            # 传输失败不得被插件当作可忽略的单页失败。
            raise RuntimeError from exc
        finally:
            self.active.discard(current)
        if error == "credential":
            raise CredentialUnavailable(info)
        if error == "cancelled":
            raise asyncio.CancelledError
        if error == "timeout":
            raise TimeoutError
        if error == "value":
            raise ValueError(info)
        if error == "network":
            raise OSError(info)
        if error is not None:
            raise RuntimeError
        return info

    async def _exchange(self, kind, data, control):
        exchange = self.state.exchange
        async with self.sending:
            self.cancel.raise_if_cancelled()
            if self.done or self.sequence >= 64:
                raise RuntimeError
            self.sequence += 1
            index = self.sequence
            message = await exchange.run(exchange.pack, self.identity, kind, data, index, control)
            future = asyncio.get_running_loop().create_future()
            self.callbacks[index] = future
            self.write(message)
        envelope = await future
        _, (stamp, error, info), mode, data = envelope
        self.state.clock.update(stamp)
        if kind == "http" and error is None:
            status, headers = info
            body = await exchange.run(exchange.unpack, self.identity, "response", envelope, True)
            info = HttpResponse(status=status, headers=headers, body=body)
        elif mode != "inline" or data is not None:
            raise RuntimeError
        return error, info

    def reply(self, identity, envelope):
        index = envelope[0]
        if (
            identity != self.identity
            or self.done
            or type(index) is not int
            or index not in self.callbacks
        ):
            raise RuntimeError
        self.callbacks.pop(index).set_result(envelope)

    async def run(self, state, payload):
        from clytie.plugin_host import Manifest, PluginHost
        from clytie.plugin_host.registry import assemble, validate_result
        from clytie.sdk.immutable import freeze
        from clytie.sdk.types import Denial, Plan, ToolCall

        _current.set(self)
        op = self.identity[2]
        try:
            if op == "start":
                if isinstance(payload, list):
                    files = state.exchange = Exchange(payload[1])
                    payload = await files.run(files.unpack, self.identity, "call", payload)
                manifest = Manifest(Path.cwd() / "plugin.json", payload)
                cls, _ = PluginHost._entry(manifest, 1)
                state.plugin = cls()
                ctx = SimpleNamespace(clock=state.clock, config=freeze(payload["config"]))
                if state.exchange:
                    zone = payload["zone"]
                    ctx.clock.local_tz = (
                        ZoneInfo(zone)
                        if isinstance(zone, str)
                        else timezone(timedelta(seconds=zone))
                    )
                    ctx.clock.update(payload["stamp"])
                    ctx.http = Http()
                    if payload["credentials"]:
                        ctx.credentials = Credentials()
                await state.plugin.start(ctx)
                runtime = SimpleNamespace(plugin=state.plugin, manifest=manifest, priority=0)
                state.tools = {
                    reg.key: reg.implementation for reg in assemble(runtime) if reg.point == "tool"
                }
                self.send("ok", list(state.tools))
            elif op == "stop":
                await state.plugin.stop()
                self.send("ok", None)
            else:
                exchange = state.exchange
                if exchange:
                    state.clock.update(payload[1])
                    payload = await exchange.run(exchange.unpack, self.identity, "call", payload)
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
                kind = "denied" if isinstance(result, Denial) else "ok"
                data = result if isinstance(result, str) else result.model_dump(mode="json")
                if exchange:
                    self.write(await exchange.run(exchange.pack, self.identity, kind, data))
                else:
                    self.send(kind, data)
        except asyncio.CancelledError:
            # gather 的一条分支可能在跳转前看到取消，其他分支还在取页。
            # 等已有读取结束再交还执行位置，宽限仍由内核控制。
            if self.active:
                await asyncio.gather(*self.active, return_exceptions=True)
            self.send("cancelled", None)
        except Exception:
            self.send("broken" if state.exchange else "failed", None)
        finally:
            self.done = True


def receive(stopping):
    line = sys.stdin.buffer.readline(LIMIT + 1)
    if not line and stopping:
        return None
    if not line.endswith(b"\n") or len(line) > LIMIT:
        os._exit(1)
    return json.loads(line)


async def serve():
    output, sys.stdout = sys.stdout.buffer, sys.stderr
    state = SimpleNamespace(clock=Clock(), exchange=None)
    request = None
    while True:
        message = await asyncio.to_thread(receive, request and request.identity[2] == "stop")
        if message is None:
            return
        identity, kind, value = message
        if kind == "call":
            if request and not request.done:
                raise RuntimeError
            request = Request(identity, output, state)
            request.task = asyncio.create_task(request.run(state, value))
        elif kind == "response" and request:
            request.reply(identity, value)
        elif request and request.identity == identity and not request.done:
            if kind == "cancel":
                request.cancel.cancel(value)
                if request.wake and not request.wake.done():
                    request.wake.cancel()
            elif kind == "wake" and request.wake and not request.wake.done():
                index, stamp = value
                if index != request.sequence:
                    raise RuntimeError
                state.clock.update(stamp)
                request.wake.set_result(None)
            else:
                raise RuntimeError
        elif kind != "cancel":
            raise RuntimeError


if __name__ == "__main__":
    asyncio.run(serve())
