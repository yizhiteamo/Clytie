"""显式离线装配的普通工具。每个包一个执行位置，不排队、不重派。"""

import asyncio
import json
import math
from contextvars import ContextVar, copy_context
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from clytie.sdk import CancelToken, CredentialUnavailable
from clytie.sdk.immutable import thaw
from clytie.sdk.types import Denial, Plan, ToolResult

from .exchange import LIMIT, Exchange, frame
from .isolated_images import ImageCall, ImageTool
from .processes import ManagedProcess
from .support import finish_cleanup, timed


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
MAX_IN_FLIGHT = 10


class ToolCallScope:
    """仅在内核为一次工具调用创建的独立任务中绑定。"""

    def __init__(self, token, deadline, finalization, expire):
        self.waiter = token.child()
        self.deadline = datetime.fromisoformat(deadline) if deadline else None
        self.remaining = 10
        self.finalization = finalization
        self.decoded = None
        self.worker_failed = False
        self.expire = expire
        self.binding = _current.set(self)

    def close(self):
        _current.reset(self.binding)

    async def budget(self, clock):
        if self.deadline:
            left = (self.deadline - clock.now()).total_seconds()
            if left <= 0:
                await self.expire()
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
    def __init__(self, runtime, clock, log, check=None, host=None, *, entry_digest=None):
        self.host = host
        self.entry_digest = entry_digest
        self.child = self._verified = None
        self._stopped = self._clean_eof = False
        self.image_tool = self.images = self.page_deadline = None
        self.io_tasks = set()
        self.inflight = {}
        self.revoked = set()
        self.check = check
        self.exchange = None
        self.callbacks = set()
        self.http_tasks = set()
        self.serving = set()
        self.packing = set()
        self.service_cancelled = False
        self.runtime, self.clock, self.log = runtime, clock, log
        self.run = uuid4().hex
        self.withdrawn = CancelToken()
        self.process = self.reaper = self.reader = None
        self._reaped = None
        self.pending = self.wake = None
        self.identity = None

    @property
    def busy(self):
        return self.pending is not None

    @property
    def unsettled(self):
        if self._reaped is not self.process:
            return True
        if (
            self.entry_digest is not None
            and self.process
            and (
                not self.process.reaped(self.child)
                or not self.reaper
                or (self.reader and not self.reader.done())
                or self.busy
                or self.inflight
                or self.callbacks
                or self.serving
                or self.packing
                or self.http_tasks
                or self.io_tasks
                or self.runtime.calls
            )
        ):
            return True
        if self.process is not None and (not self.process.waited or self.reaper is None):
            return True
        return any(
            not task.done() or task.cancelled() or task.exception() is not None
            for task in (self.reaper, self.reader)
            if task is not None
        )

    def _binding(self):
        return (
            self.runtime.companion_id,
            self.runtime.manifest.id,
            self.run,
            self.entry_digest,
            self.process,
            self.child,
        )

    @property
    def ready(self):
        return (
            self._verified is not None
            and self._verified == self._binding()
            and self.process._process is self.child
            and self.process.returncode is None
            and not self.child.stdin.is_closing()
            and not self.withdrawn.cancelled
            and self.reaper is None
            and not self.reader.done()
        )

    @property
    def exited_cleanly(self):
        return (
            self._stopped
            and self._clean_eof
            and self._verified is not None
            and self._verified == self._binding()
            and not self.unsettled
            and self.process.returncode == 0
            and not self.runtime.stop_errors
        )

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
            or (not self.check and (data["permissions"] or ctx.config))
            or set(contributions) != {"tools"}
            or not contributions["tools"]
        ):
            raise ToolFailure()
        tools = [dict(name=d["name"], factory=d["factory"]) for d in contributions["tools"]]
        payload = dict(id=manifest.id, entry=data["entry"], contributes={"tools": tools}, config={})
        expected = [d["name"] for d in tools]
        if self.entry_digest is not None:
            payload["entry_digest"] = self.entry_digest
            expected = [manifest.id, self.run, self.entry_digest, expected]
        if self.check and (
            set(data["permissions"]) != {"network.public", "assets.write"}
            or self.runtime.granted_permissions != set(data["permissions"])
            or not self.check(ctx.config)
        ):
            raise ToolFailure()
        if isinstance(self.check, ImageTool):
            if self.check.name not in {tool["name"] for tool in tools}:
                raise ToolFailure()
            # 取页计时适用于关图配置，写图能力仍只给开图的工具。
            payload["page_tool"] = self.check.name
            if self.check.limit(ctx.config):
                self.image_tool = payload["image_tool"] = self.check.name
        self.process, cancelled = await finish_cleanup(
            ManagedProcess.start_worker(
                Path(__file__).with_name("tool_worker.py"),
                cwd=manifest.path.parent,
                clock=self.clock,
                limit=LIMIT,
                withdrawn=self.withdrawn,
            )
        )
        self.child = self.process._process
        binding = self._binding() if self.entry_digest is not None else None
        try:
            if cancelled:
                raise asyncio.CancelledError
            if self.check:
                self.exchange, cancelled = await finish_cleanup(asyncio.to_thread(Exchange))
                if cancelled:
                    raise asyncio.CancelledError
                zone = self.clock.local_tz
                payload.update(
                    config=thaw(ctx.config),
                    credentials=hasattr(ctx, "credentials"),
                    stamp=self._stamp(),
                    zone=getattr(zone, "key", None) or zone.utcoffset(None).total_seconds(),
                )
            self.reader = asyncio.create_task(self._listen())
            if await self.request("start", None, payload) != expected:
                raise ToolFailure()
            if binding is not None:
                self._verified = binding
                if not self.ready:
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
        for task in self.callbacks:
            task.cancel()
        self.reaper = asyncio.create_task(self._reap(graceful))

    async def _reap(self, graceful):
        # A failed kill or slow OS notification must not release the record lease.
        process = self.process
        cleanup = asyncio.create_task(process.reap_worker(graceful=graceful))
        try:
            await timed(asyncio.shield(cleanup), self.clock, 5)
        except Exception:
            self.log.error("plugin.worker_exit_pending", plugin_id=self.runtime.manifest.id)
            await process.wait_exit()
            await asyncio.gather(cleanup, return_exceptions=True)
        if self.callbacks:
            await asyncio.gather(*self.callbacks, return_exceptions=True)
        # 完整结果已交宿主后，核验仍可能由解码派生首帧写入。先等派发结束再收齐 I/O。
        if self.image_tool and self.runtime.calls:
            await asyncio.gather(*self.runtime.calls, return_exceptions=True)
        if self.http_tasks or self.io_tasks:
            await asyncio.gather(*self.http_tasks, *self.io_tasks, return_exceptions=True)
        if self.exchange:
            try:
                await self.exchange.close()
            except (OSError, ValueError):
                self.log.error("plugin.exchange_cleanup_failed", plugin_id=self.runtime.manifest.id)
                raise
        self._reaped = process

    async def stop(self):
        if self.process is None:
            return
        try:
            if self.reaper is None:
                await self.request("stop", None, None)
                self._stopped = self.reaper is None
                self._retire(graceful=True)
        except BaseException:
            # Keep the original stop error even if cleanup is also delayed.
            self._retire()
            try:
                await self.join()
            except Exception:
                self.log.error("plugin.worker_exit_pending", plugin_id=self.runtime.manifest.id)
            raise
        await self.join()

    async def join(self):
        if self.reaper is not None:
            await timed(asyncio.shield(self.reaper), self.clock, 5)
            if self.reader:
                await self.reader

    def _stamp(self):
        return [self.clock.now().isoformat(), self.clock.monotonic()]

    def track_http(self, operation):
        # 单页超时立即交回。后端实际结束前，原调用的凭证和包的停机责任仍在。
        return self.track(operation, self.http_tasks)

    def track_io(self, operation):
        return self.track(operation, self.io_tasks)

    def track(self, operation, tasks):
        task = asyncio.ensure_future(operation)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        scope = _current.get()
        if scope:
            scope.finalization.track(task)
        return task

    async def _respond(self, index, message):
        # write 在首次让出前提交整帧。drain 期间，对端已可继续下一跳。
        self.inflight.pop(index, None)
        self.outstanding -= 1
        await self.process.write(message)

    async def _expire_get(self, identity, index, task, deadline):
        # 后端已有自己的超时。交换线程不能强停，到期先结算该次 GET。
        try:
            remaining = deadline - self.clock.monotonic()
            if remaining > 0:
                await self.clock.sleep(remaining)
            if self.inflight.get(index) is task and task not in self.serving and not self.reaper:
                await self._get_timeout(identity, index)
        except (OSError, ValueError):
            self._retire()

    async def _get_timeout(self, identity, index):
        if self.images and self.images.downloads[0].get == index:
            self.images.revoke(index)
        message = self.exchange.pack(
            identity, "response", None, index, [self._stamp(), "timeout", None]
        )
        await self._respond(index, message)

    async def _http(self, index, data, control, http_deadline):
        images, ctx = self.images, self.runtime.ctx
        method, url, raw = data
        if self.page_deadline is not None and method != "GET":
            raise RuntimeError
        if images:
            sampled_at, options, branch = control
            if images.expired(branch):
                raise TimeoutError
        else:
            sampled_at, options = control
        # 已超时但还在清理的请求也计入包的并发上限。
        if len(self.http_tasks) >= MAX_IN_FLIGHT:
            raise OSError("fetch_failed")
        request_body = raw.encode("latin1") if raw is not None else None
        # 插件已扣除前几跳，只补扣本次回调到实际派发之间的时间。
        timeout = options.get("timeout_s")
        if type(timeout) in (int, float) and timeout > 0 and math.isfinite(timeout):
            now = self.clock.monotonic()
            if http_deadline is not None:
                remaining = http_deadline - now
            else:
                remaining = timeout - max(0, now - sampled_at)
            if remaining <= 0:
                raise TimeoutError
            options["timeout_s"] = remaining
        result = await ctx.http.request(method, url, body=request_body, **options)
        if images:
            images.downloaded(branch, index)
        return [result.status, dict(result.headers)], result.body

    async def _serve(self, identity, kind, envelope):
        timer = http_deadline = None
        try:
            index, control, *_ = envelope
            exchange = self.exchange
            current = asyncio.current_task()
            images = self.images
            if kind == "http" and self.inflight.get(index) is current:
                if images:
                    sampled, options, branch = control
                    http_deadline = images.begin(branch, index, sampled, options.get("timeout_s"))
                if self.page_deadline is not None and http_deadline is None:
                    # 主页面各跳共用首次取页上限，沿用插件已经扣过的余量。
                    sampled, options = control[:2]
                    self.page_deadline = min(
                        self.page_deadline, sampled + min(20, options["timeout_s"])
                    )
                    http_deadline = self.page_deadline
                if http_deadline is not None:
                    timer = asyncio.create_task(
                        self._expire_get(identity, index, current, http_deadline)
                    )
            # 空载校时无需读盘，等待线程池可能让已解包的页面错过截止。
            if (
                kind == "clock"
                and not exchange.closing
                and envelope == [index, None, "inline", None]
            ):
                data = exchange.unpack(identity, kind, envelope)
            else:
                data = await exchange.run(exchange.unpack, identity, kind, envelope, kind == "put")
            # 文件仍须按原身份核验并消费。撤销后同一编号可能已属于另一调用。
            if current in self.packing and self.inflight.get(index) is not current:
                return
            if kind == "put":
                self.packing.discard(current)
            ctx = self.runtime.ctx
            body = error = None
            self.serving.add(current)
            try:
                if index in self.revoked or self.service_cancelled:
                    raise asyncio.CancelledError
                if kind == "clock":
                    if data is not None or control is not None:
                        raise RuntimeError
                    info = None
                elif kind == "put":
                    if not images:
                        raise RuntimeError
                    write = self.track_io(images.put(data, control, index))
                    error, info = await asyncio.shield(write)
                elif kind == "credential":
                    info, interrupted = await finish_cleanup(ctx.credentials.read(data))
                    if interrupted:
                        raise asyncio.CancelledError
                else:
                    info, body = await self._http(index, data, control, http_deadline)
            except asyncio.CancelledError:
                if self.reaper is not None:
                    return
                if identity != self.identity or self.pending.done():
                    raise ValueError
                # 服务自行取消时只结束本次调用的同伴，不取消原令牌或旧请求的清理。
                if index not in self.revoked and not self.service_cancelled:
                    self.service_cancelled = True
                    for sibling in self.serving - {current, self.wake}:
                        sibling.cancel()
                error, info = "cancelled", None
            except CredentialUnavailable as exc:
                error, info = "credential", exc.code
            except TimeoutError:
                error, info = "timeout", None
            except ValueError as exc:
                if kind == "put":
                    raise
                error, info = "value", str(exc)
                if "max_bytes" in info:
                    info = "max_bytes"
                elif info not in {
                    "blocked_address",
                    "HTTP redirect limit exceeded",
                    "HTTP redirect scheme downgrade forbidden",
                }:
                    info = "fetch_failed"
            except OSError as exc:
                if kind == "put":
                    raise
                error, info = "network", str(exc)
                if info not in {
                    "dns_failed",
                    "tls_failed",
                    "connection_refused",
                    "connection_reset",
                    "invalid_payload",
                }:
                    info = "fetch_failed"
            finally:
                self.serving.discard(current)
            if self.reaper is not None:
                return
            if http_deadline is not None:
                if index in self.revoked:
                    await self._respond(index, frame(identity, "withdrawn", [index]))
                    return
                if error == "cancelled":
                    timer.cancel()
                elif self.clock.monotonic() >= http_deadline:
                    await self._get_timeout(identity, index)
                    return
            response_at = self._stamp()
            try:
                if kind not in {"clock", "put"}:
                    message = await exchange.prepare(
                        identity, "response", body, index, [response_at, error, info]
                    )
            except ValueError:
                if kind != "credential":
                    raise
                message = exchange.pack(
                    identity, "response", None, index, [self._stamp(), "credential", "unreadable"]
                )
            if current in self.packing and self.inflight.get(index) is not current:
                # 已确认撤销，甚至可能正在复用同一编号，不能再触碰当前调用。
                await exchange.discard(message)
                return
            if self.identity != identity or self.pending.done():
                raise ValueError
            if index in self.revoked:
                if kind not in {"clock", "put"}:
                    await exchange.discard(message)
                message = frame(identity, "withdrawn", [index])
            elif (
                http_deadline is not None
                and error != "cancelled"
                and self.clock.monotonic() >= http_deadline
            ):
                # 打包返回时计时协程可能还没恢复。先结算编号，再回收未发送的文件。
                try:
                    await self._get_timeout(identity, index)
                finally:
                    await exchange.discard(message)
                return
            elif kind in {"clock", "put"}:
                if kind == "put" and info and not error and images.expired(control[0]):
                    images.revoke(index)
                    info = None
                stamp = self._stamp()
                if (
                    kind == "clock"
                    and self.page_deadline is not None
                    and error is None
                    and stamp[1] >= self.page_deadline
                ):
                    if images:
                        images.revoke(images.downloads[0].get)
                    error = "timeout"
                message = exchange.pack(identity, "response", None, index, [stamp, error, info])
            await self._respond(index, message)
        except (Exception, asyncio.CancelledError):
            self._retire()
            # 已撤销的回调可能晚于顶层返回才发现传输故障。
            scope = _current.get()
            if scope and asyncio.current_task() in self.packing:
                scope.finalization.track(self.reaper)
        finally:
            if timer is not None:
                timer.cancel()

    async def _wake(self, identity, index, deadline):
        try:
            remaining = deadline - self.clock.monotonic()
            if remaining > 0 and index not in self.revoked:
                self.serving.add(asyncio.current_task())
                try:
                    await self.clock.sleep(remaining)
                except asyncio.CancelledError:
                    if index not in self.revoked:
                        raise
                finally:
                    self.serving.discard(asyncio.current_task())
            if self.identity == identity and not self.pending.done():
                message = (
                    frame(identity, "withdrawn", [index])
                    if index in self.revoked
                    else frame(identity, "wake", [index, self._stamp()])
                )
                await self._respond(index, message)
        except (OSError, ValueError):
            self._retire()

    async def _listen(self):
        try:
            while line := await self.process.worker_line():
                identity, kind, value = json.loads(line)
                if (
                    not line.endswith(b"\n")
                    or self.reaper
                    or identity != self.identity
                    or not self.busy
                    or self.pending.done()
                ):
                    break
                if kind == "slot" and self.images:
                    self.images.slot(value)
                elif kind == "received" and self.images:
                    branch, index = value
                    if type(index) is not int or index in self.inflight:
                        break
                    timely = self.images.received(branch, index)
                    await self.process.write(
                        frame(identity, "checked", [index, timely, self._stamp()])
                    )
                elif kind == "withdraw":
                    if type(value) is not int or not 1 <= value <= self.sequence:
                        break
                    if value not in self.revoked:
                        self.revoked.add(value)
                        if self.images:
                            self.images.revoke(value)
                        task = self.inflight.get(value)
                        if task in self.serving:
                            task.cancel()
                        elif task in self.packing:
                            await self._respond(value, frame(identity, "withdrawn", [value]))
                elif kind in {"credential", "http", "clock", "put", "sleep"}:
                    index = value[0]
                    if (
                        type(index) is not int
                        or index != self.sequence + 1
                        or index > 64
                        or (kind != "sleep" and (not self.exchange or identity[2] != "execute"))
                        or (kind == "put" and not self.images)
                        or (
                            kind != "sleep"
                            and self.outstanding
                            >= MAX_IN_FLIGHT + int(self.wake in self.inflight.values())
                        )
                    ):
                        break
                    if kind == "sleep":
                        _, sampled, seconds = value
                        if (
                            type(seconds) not in (float, int)
                            or not math.isfinite(seconds)
                            or seconds <= 0
                            or self.wake
                            and not self.wake.done()
                        ):
                            break
                        if sampled is None:
                            sampled = self.clock.monotonic()
                        if type(sampled) not in (int, float) or not math.isfinite(sampled):
                            break
                        deadline = sampled + seconds
                        if self.images:
                            deadline = self.images.restrict(deadline)
                        operation = self._wake(identity, index, deadline)
                    else:
                        operation = self._serve(identity, kind, value)
                    self.sequence = index
                    self.outstanding += 1
                    if kind == "put" or (kind == "http" and self.page_deadline is not None):
                        # 管道中可能紧跟撤销。首次调度前即由原调用持有读入责任。
                        task = self.context.run(self.track, operation, self.packing)
                    else:
                        task = self.context.run(asyncio.create_task, operation)
                    self.inflight[index] = task
                    if kind == "sleep":
                        self.wake = task
                    self.callbacks.add(task)
                    task.add_done_callback(self.callbacks.discard)
                else:
                    if kind == "broken" or self.outstanding:
                        break
                    self.pending.set_result((kind, value))
            else:
                self._clean_eof = True
        except (
            OSError,
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
            KeyError,
            IndexError,
        ):
            pass
        finally:
            self._retire()

    def _decode(self, op, call_id, kind, value):
        if self.service_cancelled and op == "execute":
            raise asyncio.CancelledError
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
                if (
                    result.call_id == call_id
                    and not result.assets
                    and (result.material is None or self.exchange)
                ):
                    if not result.material or not result.material.images:
                        return result
                    if self.images:
                        self.images.validate(result.material.images)
                        return result
        raise ValueError("invalid tool response")

    async def request(self, op, call_id, payload, cancel=None):
        start = self.clock.monotonic()
        scope = _current.get() if call_id is not None else None
        preparing = op in {"idempotency_key", "prepare"}
        if scope and preparing:
            cancel = scope.waiter
            seconds = await scope.budget(self.clock)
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
        transfer = self.exchange if call_id is not None else None
        if op == "execute" and self.image_tool and payload[0] == self.image_tool:
            try:
                self.images = ImageCall(self)
            except PermissionError:
                raise ToolFailure() from None
        if op == "execute" and isinstance(self.check, ImageTool) and payload[0] == self.check.name:
            self.page_deadline = math.inf  # 由首个取页 GET 的采样值确定。
        self.context = copy_context()
        self.pending = asyncio.get_running_loop().create_future()
        self.identity, self.sequence, self.outstanding = identity, 0, 0
        self.service_cancelled = False
        self.revoked.clear()

        sent = asyncio.Event()

        async def exchange():
            if op == "start" and self.exchange:
                message = await self.exchange.run(
                    self.exchange.pack, identity, "call", payload, 0, str(self.exchange.root)
                )
            elif transfer:
                message = await transfer.run(
                    transfer.pack, identity, "call", payload, 0, self._stamp()
                )
            else:
                # 第一阶段的超长入参在发送前拒绝，通道仍可复用。
                try:
                    message = frame(identity, "call", payload)
                except (ValueError, TypeError, RecursionError):
                    raise ToolFailure() from None
            await self.process.write(message)
            sent.set()
            kind, value = await asyncio.shield(self.pending)
            if transfer and kind in {"ok", "denied"}:
                if value[0] != 0 or value[1] is not None:
                    raise ValueError
                value = await transfer.run(transfer.unpack, identity, kind, value)
            result = self._decode(op, call_id, kind, value)
            if scope and op == "execute":
                scope.decoded = result
            return result

        async def expire():
            await self.clock.sleep(max(0, start + seconds - self.clock.monotonic()))

        async def control():
            await cancel.wait()
            if not preparing:
                await sent.wait()
                if not self.pending.done():
                    await self.process.write(frame(identity, "cancel", cancel.reason))
                # 收到文件引用尚未取得完整结果，辅助入口仍受原时限保护。
                await asyncio.wait([operation])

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
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            if not self.pending.done() or (transfer and not operation.done()):
                self._retire()
            raise
        except (ValueError, OSError, TypeError, RecursionError, KeyError, IndexError) as exc:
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
            if self.images:
                self.images.downloads.clear()
            self.page_deadline = None
            self.identity = self.pending = self.context = self.images = None
            self.inflight.clear()
            self.revoked.clear()
            if scope and self.reaper is not None and not self.reaper.done():
                scope.finalization.track(self.reaper)
            if scope and preparing:
                scope.remaining -= self.clock.monotonic() - start
            await asyncio.gather(*waits, return_exceptions=True)
            if scope and preparing:
                await scope.budget(self.clock)
