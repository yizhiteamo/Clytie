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
from clytie.plugin_host.support import finish_cleanup
from clytie.sdk import CancelToken, CredentialUnavailable
from clytie.sdk.context import ServiceUnavailable
from clytie.sdk.types import AssetRef, HttpResponse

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
        sampled = self.monotonic() if request.state.exchange else None
        async with request.sending:
            if request.wake or request.done or request.sequence >= 64:
                raise RuntimeError
            request.cancel.raise_if_cancelled()
            index = request.sequence + 1
            request.send("sleep", [index, sampled, seconds])
            request.sequence = index
            request.wake_index = index
            request.wake = asyncio.current_task()
        try:
            stamp = await request.wait(index)
            self.update(stamp)
        finally:
            request.wake = request.wake_index = None


class WriteFailed(Exception):
    pass


class AssetWriter:
    async def put(self, data, media_type, origin):
        request = _current.get()
        task = asyncio.current_task()
        if not request.images or task not in request.downloads:
            raise RuntimeError
        control = [request.branches[task], request.downloads.pop(task), media_type, origin]
        ref = await request.ask("put", bytes(data), control)
        return AssetRef.model_validate(ref) if ref else None


class Credentials:
    async def read(self, ref):
        return await _current.get().ask("credential", ref)


class Http:
    async def request(self, method, url, *, body=None, **options):
        request = _current.get()
        # 等待发送锁时，其他回调可能推进可见时钟。先固定本次预算的起点。
        sampled_at = request.state.clock.monotonic()
        task = asyncio.current_task()
        control = [sampled_at, options]
        if request.images:
            request.downloads.pop(task, None)
            if task not in request.branches:
                # 插件已取得位置。先通知宿主，不能等拿到发送锁才开始计时。
                request.branches[task] = len(request.branches)
                request.send("slot", request.branches[task])
            control.append(request.branches[task])
        response = await request.ask(
            "http",
            [method, url, body.decode("latin1") if body is not None else None],
            control,
        )
        # 独立 POST 不占用后续页面预算。
        if method == "POST" and "timeout_s" not in options and not request.cancel.cancelled:
            await request.ask("clock", None)
        return response


class Request:
    def __init__(self, identity, output, state):
        self.identity, self.output, self.state = identity, output, state
        self.cancel = CancelToken()
        self.sequence, self.wake, self.done = 0, None, False
        self.callbacks = {}
        self.wake_index = None
        self.sending = asyncio.Lock()
        self.active = set()
        self.page = self.images = self.broken = False
        self.branches = {}
        self.downloads = {}
        self.withdrawing = set()
        self.checking = set()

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
        except Exception as exc:
            # 传输失败不得被插件当作可忽略的单页失败。
            self.broken = True
            raise RuntimeError from exc
        finally:
            self.active.discard(current)
        # 2B 主页面每跳解包后、映射普通错误前校时，开图和关图共用首次取页截止。
        if (
            kind == "http"
            and self.page
            and current is self.task
            and data[0] == "GET"
            and error in (None, "value", "network")
            and not self.cancel.cancelled
        ):
            await self.ask("clock", None)
        if error == "cache":
            raise ServiceUnavailable(info)
        if error == "write":
            raise WriteFailed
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
            index = self.sequence + 1
            message = await exchange.prepare(self.identity, kind, data, index, control)
            if self.cancel.cancelled:
                await exchange.discard(message)
                self.cancel.raise_if_cancelled()
            self.write(message)
            self.sequence = index
        envelope = await self.wait(index)
        _, (stamp, error, info), mode, data = envelope
        self.state.clock.update(stamp)
        if kind == "http" and error is None:
            status, headers = info
            # 内联正文只需还原字节。排队等待文件线程会占住已到期的下载位置。
            if mode == "inline" and isinstance(data, str) and not exchange.closing:
                body = exchange.unpack(self.identity, "response", envelope, True)
            else:
                body, interrupted = await finish_cleanup(
                    exchange.run(exchange.unpack, self.identity, "response", envelope, True)
                )
                if interrupted:
                    raise asyncio.CancelledError
        elif mode != "inline" or data is not None:
            raise RuntimeError
        if kind == "http" and self.images and control[2] and error != "cancelled":
            # 失败的 GET 也在解包后校时，补位不继承前一图的回程耗时。
            self.checking.add(index)
            self.send("received", [control[2], index])
            _, timely, stamp = await self.wait(index)
            self.state.clock.update(stamp)
            if not timely and error is None:
                return "timeout", None
        if kind == "http" and error is None:
            if self.images and 200 <= status < 300:
                self.downloads[asyncio.current_task()] = index
            info = HttpResponse(status=status, headers=headers, body=body)
        return error, info

    async def wait(self, index):
        future = self.callbacks[index] = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # 在途回复可能抢在撤销之前进入管道。消费它，但不再交给插件。
            if not future.done():
                self.withdrawing.add(index)
                self.send("withdraw", index)

            async def drain():
                reply = await future
                if reply and len(reply) == 4 and reply[2] == "file":
                    files = self.state.exchange
                    await files.run(files.unpack, self.identity, "response", reply, True)

            await finish_cleanup(drain())
            raise

    def reply(self, identity, envelope, kind="response"):
        index = envelope[0]
        if (
            identity != self.identity
            or self.done
            or type(index) is not int
            or index not in self.callbacks
            or (kind == "withdrawn" and index not in self.withdrawing)
            or (kind != "withdrawn" and (kind == "wake") != (index == self.wake_index))
            or (kind == "checked") != (index in self.checking)
            or (kind == "checked" and (len(envelope) != 3 or type(envelope[1]) is not bool))
        ):
            raise RuntimeError
        self.checking.discard(index)
        self.withdrawing.discard(index)
        value = None if kind == "withdrawn" else envelope[1] if kind == "wake" else envelope
        self.callbacks.pop(index).set_result(value)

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
                digest = payload.get("entry_digest")
                if digest is not None and manifest.id != Path.cwd().name:
                    raise ValueError("unexpected worker package")
                cls, _ = PluginHost._entry(manifest, 1, entry_digest=digest)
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
                    state.page_tool = payload.get("page_tool")
                    state.image_tool = payload.get("image_tool")
                    if state.image_tool:
                        ctx.asset_writer = AssetWriter()
                    if payload["credentials"]:
                        ctx.credentials = Credentials()
                await state.plugin.start(ctx)
                runtime = SimpleNamespace(plugin=state.plugin, manifest=manifest, priority=0)
                state.tools = {
                    reg.key: reg.implementation for reg in assemble(runtime) if reg.point == "tool"
                }
                ready = list(state.tools)
                if digest is not None:
                    ready = [manifest.id, self.identity[0], digest, ready]
                self.send("ok", ready)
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
                    self.page = name == getattr(state, "page_tool", None)
                    self.images = name == getattr(state, "image_tool", None)
                    if self.images:
                        self.branches[asyncio.current_task()] = 0
                    result = await tool.execute(Plan.model_validate(value), inv, self.cancel)
                else:
                    call = ToolCall.model_validate(value)
                    if op == "idempotency_key":
                        result = tool.idempotency_key(call, inv)
                    else:
                        result = await tool.prepare(call, inv)
                if self.broken or self.callbacks:
                    raise RuntimeError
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
            self.send("broken" if self.broken else "cancelled", None)
        except WriteFailed:
            self.send("broken" if self.broken else "failed", None)
        except Exception:
            self.send("broken" if state.exchange else "failed", None)
        finally:
            self.branches.clear()
            self.downloads.clear()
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
        elif kind in {"response", "wake", "withdrawn", "checked"} and request:
            request.reply(identity, value, kind)
        elif request and request.identity == identity and not request.done:
            if kind == "cancel":
                request.cancel.cancel(value)
                if request.wake and not request.wake.done():
                    request.wake.cancel()
            else:
                raise RuntimeError
        elif kind != "cancel":
            raise RuntimeError


if __name__ == "__main__":
    asyncio.run(serve())
