"""显式离线装配的普通工具。每个包一个执行位置，不排队、不重派。"""

import asyncio
import json
import math
import threading
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from clytie.sdk import CancelToken
from clytie.sdk.types import Denial, Plan, ToolResult

from .processes import ManagedProcess
from .support import finish_cleanup, timed
from .tool_worker import LIMIT, frame


class ToolFailure(Exception):
    def __init__(self, code="tool_failed"):
        self.code = code

    def result(self, call_id):
        text = {"tool_busy": "工具正在忙", "tool_timeout": "工具响应超时"}.get(
            self.code, "工具暂时不可用"
        )
        return ToolResult(
            call_id=call_id,
            status="error",
            content=text,
            data={},
            error={"code": self.code, "message": ""},
        )


_current = ContextVar("isolated_call", default=None)


class ToolCallScope:
    """仅在内核为一次工具调用创建的独立任务中绑定。"""

    def __init__(self, token, deadline, finalization):
        self.token = token
        self.waiter = token.child()
        self.deadline = datetime.fromisoformat(deadline) if deadline else None
        self.remaining = 10
        self.finalization = finalization
        self.decoded = None
        self.worker_failed = False
        self.cancel_committed = threading.Event()
        self.binding = _current.set(self)

    def close(self):
        _current.reset(self.binding)

    def deadline_reason(self):
        return "cancelled" if self.cancel_committed.is_set() else "deadline"

    def budget(self, clock):
        if self.deadline:
            left = (self.deadline - clock.now()).total_seconds()
            if left <= 0:
                self.token.cancel(self.deadline_reason())
            return min(left, self.remaining)
        return self.remaining


class Prepared(Plan):
    run: str
    tool: str
    trace: str
    call_id: str


class IsolatedTool:
    def __init__(self, package, name):
        self.package, self.name = package, name

    def claim_guard(self, plan, registered):
        # The storage queue may outlive this registration. Pass only a one-way
        # signal, never the host or an event-loop callback, to the claim transaction.
        if registered and plan.run == self.package.run and self.package.process.returncode is None:
            return self.package.withdrawn
        withdrawn = CancelToken()
        withdrawn.cancel("unavailable")
        return withdrawn

    def _call(self, op, value, inv, call_id, cancel=None):
        context = dict(companion_id=inv.companion_id, trace_id=inv.trace_id, task_id=inv.task_id)
        return self.package.request(op, call_id, [self.name, value, context], cancel)

    def idempotency_key(self, call, inv):
        return self._call("idempotency_key", call.model_dump(mode="json"), inv, call.call_id)

    async def prepare(self, call, inv):
        plan = await self._call("prepare", call.model_dump(mode="json"), inv, call.call_id)
        if isinstance(plan, Denial):
            return plan
        return Prepared(
            **plan.model_dump(mode="json"),
            run=self.package.run,
            tool=self.name,
            trace=inv.trace_id,
            call_id=call.call_id,
        )

    async def execute(self, plan, inv, cancel):
        if not isinstance(plan, Prepared) or (plan.run, plan.tool, plan.trace) != (
            self.package.run,
            self.name,
            inv.trace_id,
        ):
            raise ToolFailure()
        cancel.raise_if_cancelled()
        return await self._call(
            "execute",
            plan.model_dump(mode="json", include=set(Plan.model_fields)),
            inv,
            plan.call_id,
            cancel,
        )


class IsolatedPackage:
    def __init__(self, runtime, clock, log):
        self.runtime, self.clock, self.log = runtime, clock, log
        self.run = uuid4().hex
        self.withdrawn = CancelToken()
        self.process = self.reaper = self.reader = None
        self.pending = self.wake = None
        self.identity = None

    @property
    def busy(self):
        return self.pending is not None

    @property
    def pid(self):
        return self.process._process.pid

    def factory(self, name):
        return IsolatedTool(self, name)

    async def start(self, ctx):
        manifest = self.runtime.manifest
        data = manifest.data
        contributions = data["contributes"]
        if (
            data["category"] != "tool"
            or data["permissions"]
            or ctx.config
            or set(contributions) != {"tools"}
            or not contributions["tools"]
        ):
            raise ToolFailure()
        tools = [dict(name=d["name"], factory=d["factory"]) for d in contributions["tools"]]
        payload = dict(id=manifest.id, entry=data["entry"], contributes={"tools": tools}, config={})
        self.process, cancelled = await finish_cleanup(
            ManagedProcess.start_worker(
                Path(__file__).with_name("tool_worker.py"),
                cwd=manifest.path.parent,
                clock=self.clock,
                limit=LIMIT,
                withdrawn=self.withdrawn,
            )
        )
        self.reader = asyncio.create_task(self._listen())
        try:
            if cancelled:
                raise asyncio.CancelledError
            if await self.request("start", None, payload) != [d["name"] for d in tools]:
                raise ToolFailure()
        except BaseException:
            self._retire()
            raise

    def _retire(self, *, graceful=False):
        if self.reaper is not None:
            return
        self.withdrawn.cancel("unavailable")
        if self.runtime.status == "active":
            self.runtime.status = "quiescing"
            self.log.warning(
                "plugin.worker_unavailable",
                plugin_id=self.runtime.manifest.id,
                phase=self.identity[2] if self.identity else "idle",
            )
        if self.busy and not self.pending.done():
            self.pending.set_result(("broken", None))
        self.reaper = asyncio.create_task(self._reap(graceful))

    async def _reap(self, graceful):
        # A failed kill or slow OS notification must not release the record lease.
        cleanup = asyncio.create_task(self.process.reap_worker(graceful=graceful))
        try:
            await timed(asyncio.shield(cleanup), self.clock, 5)
        except Exception:
            self.log.error("plugin.worker_exit_pending", plugin_id=self.runtime.manifest.id)
            await self.process.wait_exit()
            await asyncio.gather(cleanup, return_exceptions=True)

    async def stop(self):
        if self.process is None:
            return
        try:
            if self.reaper is None:
                await self.request("stop", None, None)
                self._retire(graceful=True)
        finally:
            self._retire()
            await self.join()

    async def join(self):
        if self.reaper is not None:
            await timed(asyncio.shield(self.reaper), self.clock, 5)
            await self.reader

    async def _wake(self, identity, index, seconds):
        try:
            await self.clock.sleep(seconds)
            if self.identity == identity and not self.pending.done():
                await self.process.write(frame(identity, "wake", index))
        except (OSError, ValueError):
            self._retire()

    async def _listen(self):
        try:
            while line := await self.process.worker_line():
                identity, kind, value = json.loads(line)
                if identity != self.identity or not self.busy or self.pending.done():
                    break
                if kind == "sleep":
                    index, seconds = value
                    if (
                        type(index) is not int
                        or index != self.sequence + 1
                        or index > 64
                        or type(seconds) not in (float, int)
                        or not math.isfinite(seconds)
                        or seconds <= 0
                        or self.wake
                        and not self.wake.done()
                    ):
                        break
                    self.sequence = index
                    self.wake = asyncio.create_task(self._wake(identity, index, seconds))
                else:
                    self.pending.set_result((kind, value))
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            pass
        finally:
            self._retire()

    def _decode(self, op, call_id, kind, value):
        if kind == "failed" and value is None:
            raise ToolFailure()
        if kind == "cancelled" and value is None and op not in {"start", "stop"}:
            raise asyncio.CancelledError
        if kind == "denied" and op == "prepare":
            return Denial.model_validate(value)
        if kind == "ok":
            if op == "start" or (op == "stop" and value is None):
                return value
            if op == "idempotency_key" and isinstance(value, str):
                return value
            if op == "prepare":
                return Plan.model_validate(value)
            if op == "execute":
                result = ToolResult.model_validate(value)
                if result.call_id == call_id and not result.assets and result.material is None:
                    return result
        raise ValueError("invalid tool response")

    async def request(self, op, call_id, payload, cancel=None):
        start = self.clock.monotonic()
        scope = _current.get() if call_id is not None else None
        preparing = op in {"idempotency_key", "prepare"}
        if scope and preparing:
            cancel = scope.waiter
            seconds = scope.budget(self.clock)
            if cancel.cancelled:
                raise ToolFailure()
        elif scope or call_id is None:
            seconds = None  # 内核已有执行截止及宽限，生命周期由宿主计时。
        else:
            seconds = 10
        if self.reaper is not None:
            raise ToolFailure()
        if self.busy:
            raise ToolFailure("tool_busy")
        identity = [self.run, uuid4().hex, op, call_id]
        try:
            message = frame(identity, "call", payload)
        except (ValueError, TypeError, RecursionError):
            raise ToolFailure() from None
        self.pending = asyncio.get_running_loop().create_future()
        self.identity, self.sequence = identity, 0

        async def exchange():
            await self.process.write(message)
            kind, value = await asyncio.shield(self.pending)
            result = self._decode(op, call_id, kind, value)
            if scope and op == "execute":
                scope.decoded = result
            return result

        async def expire():
            await self.clock.sleep(max(0, start + seconds - self.clock.monotonic()))

        async def control():
            await cancel.wait()
            if not preparing and not self.pending.done():
                await self.process.write(frame(identity, "cancel", cancel.reason))
                await asyncio.shield(self.pending)

        operation = asyncio.create_task(exchange())
        waits = [operation]
        signal = asyncio.create_task(control()) if cancel else None
        if signal:
            waits.append(signal)
        if seconds is not None:
            waits.append(asyncio.create_task(expire()))
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            if seconds is not None and self.clock.monotonic() - start >= seconds:
                raise TimeoutError
            if signal and signal.done():
                signal.result()
                if preparing and not operation.done():
                    self._retire()
                    raise ToolFailure()
            return await operation
        except asyncio.CancelledError:
            if not self.pending.done():
                self._retire()
            raise
        except (ValueError, OSError, TypeError, RecursionError) as exc:
            self._retire()
            raise ToolFailure(
                "tool_timeout" if isinstance(exc, TimeoutError) else "tool_failed"
            ) from None
        finally:
            for task in waits:
                task.cancel()
            if self.wake:
                self.wake.cancel()
                self.wake = None
            self.identity = self.pending = None
            if scope:
                if preparing:
                    scope.remaining -= self.clock.monotonic() - start
                    scope.budget(self.clock)
                if self.reaper is not None and not self.reaper.done():
                    scope.finalization.track(self.reaper)
            await asyncio.gather(*waits, return_exceptions=True)
