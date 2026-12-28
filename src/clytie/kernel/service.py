"""测试显式装配的执行入口；默认拒绝权限，不装配真实平台或模型。"""

import asyncio
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from clytie.assets.web_cache import write_owner
from clytie.backup.coordination import run_sync
from clytie.plugin_host.invocations import DispatchExpired, dispatch_limit
from clytie.plugin_host.isolated import ToolCallScope, ToolFailure
from clytie.plugin_host.material_images import HostedToolResult, tool_deadline
from clytie.plugin_host.support import HostLog, finish_cleanup
from clytie.sdk import CancelToken
from clytie.sdk.types import BusEvent, Denial, Invocation, TaskSummary, ToolResult

from .delivery import Delivery, OwnedFinalization
from .events import EventBus, background
from .feed import feed_conversation
from .ledger import EXEC_TERMINAL, cancellation_reason, cancelled_tool, dump
from .projection import capability_origin, visible
from .query import record_timings
from .queue import ConversationQueue, TaskSlots
from .reactions import Reactions

_current_trace = ContextVar("kernel_current_trace", default=None)


@contextmanager
def record_scope(trace):
    token = _current_trace.set(trace)
    try:
        yield
    finally:
        _current_trace.reset(token)


@dataclass
class _ReplyCancellation:
    reason: str | None = None
    uncertain: bool = False


class Kernel:
    def __init__(
        self,
        ledger,
        clock,
        channels,
        *,
        config=None,
        max_task_seconds=3600,
        permissions=None,
        quota=None,
        observe=None,
        task_completed=None,
        log=None,
        event_bus=None,
    ):
        self.ledger, self.clock, self.channels = ledger, clock, channels
        self.config, self.max_task_seconds = config or {}, max_task_seconds
        self.permissions = permissions or (lambda actor, tool: False)
        self.quota = quota or (lambda actor, tool: False)
        self.observe, self.task_completed = observe, task_completed
        self.log = log or HostLog()
        self.subscribers, self.events, self.tokens, self.tasks = [], [], {}, {}
        self._execution_stops = {}
        self.bus = event_bus or EventBus(clock, self.log, lambda cid, e: self.subscribers)
        self.queue = ConversationQueue(
            clock, maximum=self.config.get("agent", {}).get("max_concurrent_chats", 3)
        )
        self.task_slots = TaskSlots(clock, self.config.get("tasks", {}).get("max_concurrent", 2))
        self.queued = {}
        self.finalizations = {}
        self.grace = self.config.get("tasks", {}).get("cancel_grace_seconds", 5)
        self.delivery = Delivery(
            ledger,
            clock,
            channels,
            config=self.config.get("delivery"),
            grace=self.grace,
            on_sent=self._sent,
            on_complete=self.complete,
            log=self.log,
        )
        self.reactions = Reactions(ledger, self.delivery, clock, self.config.get("task_reactions"))
        self.reactions.finalizations = self.finalizations
        self._reaction_exceptions = set()
        self.duplicates = 0
        self.conversation_scenes = {}
        self.record_tasks = {}
        self.history_starts = {}
        self._reply_lock = threading.Lock()
        self._reply_cancellations = {}

    def bind_reply(self, trace, finalization):
        """按记录发布取消，关联保留到最后一个执行者和必要写入都已结束。"""
        with self._reply_lock:
            state = self._reply_cancellations.get(trace)
            first = state is None
            if first:
                state = self._reply_cancellations[trace] = _ReplyCancellation()

        def release():
            with self._reply_lock:
                if self._reply_cancellations.get(trace) is state:
                    del self._reply_cancellations[trace]

        def published():
            with self._reply_lock:
                if self._reply_cancellations.get(trace) is state and not state.uncertain:
                    return state.reason
            finalization.failed = True
            raise asyncio.CancelledError

        if first:
            finalization.on_complete(release)
        return published

    async def check_task_cancel(self, trace, finalization, token):
        # 通过同一所有者复核提交事实，不能用令牌通知代替。
        row = await finalization.persist(self.ledger.get, "record", trace)
        if row["cancelled"]:
            token.cancel(cancellation_reason(row))

    async def start(self):
        interrupted = await run_sync(self.ledger, self.ledger.restart)
        await self.reactions.restart(interrupted)

    async def persist(self, trace, function, *args, **kwargs):
        finalization = self.finalizations.get(trace)
        if finalization is not None:
            return await finalization.persist(function, *args, **kwargs)
        return await run_sync(self.ledger, function, *args, **kwargs)

    async def submit(self, trace, actor, operation):
        record = await self.persist(trace, self.ledger.get, "record", trace)
        finalization = self.finalizations.get(trace)

        def begin():
            with self.ledger.transaction():
                record = self.ledger.get("record", trace)
                if record["exec_status"] in EXEC_TERMINAL or record["cancelled"]:
                    return None
                record.update(exec_status="running", execution_started_at=self.ledger.now())
                self.ledger.put("record", trace, record)
                return self.ledger.history_watermark(record["conversation_id"])

        async def run():
            if finalization is not None:
                finalization.track(asyncio.current_task())
            start = await self.persist(trace, begin)
            if start is None:
                return None
            self.history_starts[trace] = start
            try:
                with record_scope(trace):
                    return await operation()
            except BaseException:
                # Storage failure can prevent sealing an aborted worker's record.
                self.task_slots.release(trace)
                raise
            finally:
                self.history_starts.pop(trace, None)

        future = self.queue.submit(
            record["conversation_id"], actor, run, reserved=record.get("proactive", False)
        )
        self.queued[trace] = future
        future.add_done_callback(lambda value: self.queued.pop(trace, None))
        return future

    async def allow_reaction_exception(self, trace, intent, *, permissions=(), owner_ignore=False):
        record = await self.persist(trace, self.ledger.get, "record", trace)
        owner_exception = (
            owner_ignore
            and record["scene"] == "owner_private"
            and (record["requester"] or {}).get("role") == "owner"
        )
        if "message.react" not in permissions and not owner_exception:
            self.log.warning("reaction.denied", trace_id=trace)
            return False
        source = await self.persist(trace, self.ledger.source_inbound, record)
        if not source or not self.reactions.supports_kind(
            record["channel_id"], source["conversation"]["kind"]
        ):
            return False
        self._reaction_exceptions.add(intent.intent_id)
        return True

    def emit(self, name, payload):
        event = BusEvent(name=name, payload=payload, at=self.clock.now(), source="core")
        self.events.append(event)
        self.bus.publish(self.ledger.companion_id, event)

    async def receive(self, event, *, filter_event, finalization=None):
        event = await filter_event(event)
        if event is None:
            return None
        if event.companion_id != self.ledger.companion_id:
            raise ValueError("event belongs to another companion")
        if not event.dedupable:
            if self.observe:
                await self.observe(event)
            return None
        event_id, new = (
            await finalization.persist(self.ledger.claim_inbound, event)
            if finalization is not None
            else await run_sync(self.ledger, self.ledger.claim_inbound, event)
        )
        if not new:
            self.duplicates += 1
            self.log.debug("inbound.duplicate", event_id=event_id)
            return None
        if self.observe:
            await self.observe(event)
        return event_id

    async def open_record(self, *, finalization=None, guard=None, **kwargs):
        def open_if_allowed():
            if guard is not None and not guard():
                return None
            return self.ledger.open_record(**kwargs)

        r = (
            await finalization.persist(open_if_allowed)
            if finalization is not None
            else await run_sync(self.ledger, open_if_allowed)
        )
        if r is None:
            return None
        if finalization is not None:
            self.finalizations[r["trace_id"]] = finalization
        if r["source_event_id"]:
            self.emit(
                "message.received",
                dict(
                    event_id=r["source_event_id"],
                    trace_id=r["trace_id"],
                    conversation_id=r["conversation_id"],
                    scene=r["scene"],
                    actor_id=r["requester"]["actor_id"],
                ),
            )
        return r

    async def execute(
        self,
        trace,
        plugin_id,
        call,
        capability,
        invocation,
        *,
        schema=None,
        timeout_s=None,
        light=False,
        finalization=None,
        proactive_limit=None,
        permission_actor=None,
        on_accepted=None,
        recheck=None,
    ):
        finalization = finalization or self.finalizations.get(trace)
        operation = finalization or OwnedFinalization(self.delivery)
        state = {"cancelled": False, "executing": False, "task": None}

        def cancel():
            state["cancelled"] = True
            if scope := state.get("isolated"):
                scope.waiter.cancel("cancelled")
            self.task_slots.cancel_wait(trace)
            if state["executing"]:
                state["task"].cancel()
                return True
            return False

        follow = operation.follow if finalization is not None else operation.run

        async def invoke():
            returned = False
            try:
                result = await self._execute(
                    trace,
                    plugin_id,
                    call,
                    capability,
                    invocation,
                    finalization=operation,
                    state=state,
                    schema=schema,
                    timeout_s=timeout_s,
                    light=light,
                    proactive_limit=proactive_limit,
                    permission_actor=permission_actor,
                    on_accepted=on_accepted,
                    recheck=recheck,
                )
                if task_deadline := state.get("task_deadline"):
                    # 查重、宽限、迟到审计和存储等待都可能跨过委托的总截止。
                    token = self.tokens.setdefault(trace, CancelToken())
                    if not token.cancelled:
                        current = await operation.read(self.ledger.get, "record", trace)
                        if current["cancelled"]:
                            token.cancel(cancellation_reason(current))
                        elif self.clock.now() >= task_deadline:
                            token.cancel(await operation.persist(self.ledger.expire_task, trace))
                returned = True
                return result
            finally:
                if scope := state.get("isolated"):
                    scope.close()
                # Standalone calls have no submitted record worker to unwind.
                if (
                    (not returned or state["cancelled"])
                    and state.get("enrolled")
                    and trace not in self.queued
                ):
                    self.task_slots.release(trace)

        return await follow(invoke(), cancel=cancel)

    async def _acquire_task_slot(self, trace, grant, token, state, finalization):
        if not grant.done() and not state["cancelled"]:
            cancelled = asyncio.create_task(token.wait())
            try:
                await asyncio.wait((grant, cancelled), return_when=asyncio.FIRST_COMPLETED)
            finally:
                cancelled.cancel()
                await asyncio.gather(cancelled, return_exceptions=True)
        if token.cancelled or state["cancelled"] or not grant.done():
            self.task_slots.release(trace)
            return False
        if grant.result() is None:
            token.cancel("cancelled")
            return False
        acquired = await finalization.persist(self.ledger.acquire_task_slot, trace, *grant.result())
        if not acquired:
            self.task_slots.release(trace)
        return acquired

    async def _execute(
        self,
        trace,
        plugin_id,
        call,
        capability,
        invocation,
        *,
        finalization,
        state,
        schema=None,
        timeout_s=None,
        light=False,
        proactive_limit=None,
        permission_actor=None,
        on_accepted=None,
        recheck=None,
    ):
        r = await finalization.persist(self.ledger.get, "record", trace)
        followup = r["deadline"] is not None
        timed_light = followup and light and timeout_s is not None
        if followup:
            state["task_deadline"] = datetime.fromisoformat(r["deadline"])
        origin = capability_origin(r)
        invocation = invocation.model_copy(
            update={"origin": origin, "actor": r["requester"] if origin == "message" else None}
        )
        principal = invocation.actor
        if (
            (
                (origin == "proactive" and invocation.conversation.kind == "private")
                or (
                    origin == "feed"
                    and invocation.conversation == feed_conversation(r["channel_id"], r["scene"])
                )
            )
            and permission_actor is not None
            and permission_actor.role == "owner"
        ):
            principal = permission_actor

        def access_denial():
            if principal is None or not self.permissions(principal, call.tool):
                return Denial(reason_code="permission", message_for_model="Permission denied")
            if not self.quota(invocation.actor, call.tool):
                return Denial(reason_code="quota", message_for_model="Quota insufficient")
            return None

        if denial := access_denial():
            return denial

        def cancelled_result(reason="cancelled"):
            return cancelled_tool(call.call_id, reason)

        async def expire():
            if not token.cancelled:
                token.cancel(await finalization.persist(self.ledger.expire_task, trace))

        scope = None
        if getattr(capability, "_isolated", None) is not None:
            if state["cancelled"]:
                return cancelled_result()
            token = self.tokens.setdefault(trace, CancelToken())
            if r["cancelled"]:
                token.cancel(cancellation_reason(r))
                return cancelled_result(token.reason)

            scope = state["isolated"] = ToolCallScope(token, r["deadline"], finalization, expire)

        async def preparation_failure(exc):
            if exc.code == "tool_busy" and not scope.waiter.cancelled:
                # 初次读记录后可能已有取消提交，而通知尚未送达。
                current = await finalization.read(self.ledger.get, "record", trace)
                if current["cancelled"]:
                    token.cancel(cancellation_reason(current))
                await scope.budget(self.clock)
            if scope.waiter.cancelled:
                return cancelled_result(scope.waiter.reason)
            return exc.result(call.call_id)

        key = capability.idempotency_key(call, invocation)
        if scope:
            try:
                key = await key
            except ToolFailure as exc:
                return await preparation_failure(exc)
        complete_key = [
            self.ledger.companion_id,
            plugin_id,
            call.tool,
            r["source_event_id"] or trace,
            key,
        ]
        existing = await finalization.persist(self.ledger.find_invocation, complete_key)
        if existing:
            return await finalization.persist(self._existing, existing)
        try:
            plan = await capability.prepare(call, invocation)
        except ToolFailure as exc:
            if not scope:
                raise
            return await preparation_failure(exc)
        if isinstance(plan, Denial):
            return plan
        if scope and scope.waiter.cancelled:
            return cancelled_result(scope.waiter.reason)
        if state["cancelled"]:
            return cancelled_result()
        seconds = timeout_s or self.config.get("tasks", {}).get("default_deadline_seconds", 600)
        if seconds > self.max_task_seconds:
            self.log.warning("task.timeout_capped", tool=call.tool)
        claim_id = uuid4().hex
        claim = await finalization.persist(
            self.ledger.claim_invocation,
            trace,
            plugin_id,
            call,
            key,
            timeout=min(seconds, self.max_task_seconds),
            invocation_id=claim_id,
            schema=schema or {},
            proactive_limit=proactive_limit,
            light=light,
            **({"withdrawn": capability.claim_guard(plan)} if scope else {}),
        )
        if claim is None:
            return ToolFailure().result(call.call_id)
        if isinstance(claim, str):
            # 领取事务可能先于取消通知看到已提交的取消。
            token = self.tokens.setdefault(trace, CancelToken())
            token.cancel(claim)
            return cancelled_result(token.reason or claim)
        inv, first = claim
        if inv is None:
            return Denial(
                reason_code="proactive_limit", message_for_model="今天主动用这个能力的次数用完了"
            )

        if inv["invocation_id"] != claim_id:
            return await finalization.persist(self._existing, inv)
        token = self.tokens.setdefault(trace, CancelToken())
        if first:
            self.queue.release(r["conversation_id"], self.queued.get(trace))
            grant = self.task_slots.request(trace, invocation.actor)
            state["enrolled"] = True
            queued = not grant.done()

        def store_plan():
            with self.ledger.transaction():
                if first and queued:
                    self.ledger.audit("task.slot_wait", trace_id=trace, wait_seconds=0)
                current = self.ledger.get("invocation", inv["invocation_id"])
                current["plan"] = {"summary": plan.summary}
                self.ledger.put("invocation", inv["invocation_id"], current)

        await finalization.persist(store_plan)
        if first:
            r = await finalization.persist(self.ledger.get, "record", trace)
            self.emit(
                "task.started",
                dict(
                    task_id=r["task_id"],
                    trace_id=trace,
                    tool=r["tool"],
                    actor_id=invocation.actor.actor_id if invocation.actor else None,
                    origin=origin,
                    conversation_id=invocation.conversation.conversation_id,
                ),
            )
            acquisition = finalization.track(
                asyncio.create_task(
                    self._acquire_task_slot(trace, grant, token, state, finalization)
                )
            )
            try:
                await self.reactions.request(trace, "accepted", finalization=finalization)
                if on_accepted is not None:
                    await on_accepted()
                if not await acquisition:
                    state["cancelled"] = True
            finally:
                if not acquisition.done():
                    self.task_slots.cancel_wait(trace)
                    await asyncio.shield(acquisition)
        elif on_accepted is not None:
            await on_accepted()
        if not state["cancelled"] and not token.cancelled:
            if not await finalization.persist(self.ledger.start_invocation, inv["invocation_id"]):
                return await finalization.persist(self._existing, inv)
            r = await finalization.persist(self.ledger.get, "record", trace)
            if first:
                await self.reactions.request(trace, "running", finalization=finalization)
        if followup and r["cancelled"]:
            token.cancel(cancellation_reason(r))
        if state["cancelled"] or token.cancelled:
            result = cancelled_result(token.reason or "cancelled")
            await finalization.persist(self.ledger.finish_invocation, inv["invocation_id"], result)
            return result
        invocation = Invocation.model_validate({**dump(invocation), "task_id": r["task_id"]})
        state["task"] = asyncio.current_task()
        state["executing"] = True
        child = token.child()
        task_deadline = datetime.fromisoformat(r["deadline"]) if r["deadline"] else None
        deadline_at = task_deadline
        if timed_light or task_deadline is None:
            limit = datetime.fromisoformat(inv["claimed_at"]) + timedelta(
                seconds=min(seconds, self.max_task_seconds)
            )
            deadline_at = min(task_deadline, limit) if task_deadline else limit

        reply = None

        async def execute_capability():
            nonlocal reply
            if first and queued:
                denial = (recheck() if recheck is not None else None) or access_denial()
                if denial is not None:
                    return ToolResult(
                        call_id=call.call_id,
                        status="denied",
                        content=denial.message_for_model,
                        data={},
                        error={"code": denial.reason_code, "message": ""},
                    )
            remaining = (deadline_at - self.clock.now()).total_seconds()
            binding = tool_deadline.set(self.clock.monotonic() + remaining)
            owner = write_owner.set(finalization if followup and light and not scope else None)
            try:
                if (scope or followup) and remaining <= 0:
                    # 同一截止由外层计时器裁决，不再派发执行。
                    await child.wait()
                    return cancelled_result(child.reason)

                async def check_tool():
                    await self.check_task_cancel(trace, finalization, token)

                with dispatch_limit(child, deadline_at if followup else None, check_tool):
                    result = await capability.execute(plan, invocation, child)
                if scope and child.cancelled and result.status == "cancelled":
                    return cancelled_result(child.reason)
            except DispatchExpired:
                return cancelled_result("deadline")
            except ToolFailure as exc:
                if not scope:
                    raise
                if child.cancelled:
                    return cancelled_result(child.reason)
                scope.worker_failed = True
                return exc.result(call.call_id)
            finally:
                write_owner.reset(owner)
                tool_deadline.reset(binding)
            if light and result.assets:
                return ToolResult(
                    call_id=call.call_id,
                    status="error",
                    content="",
                    data={},
                    error={"code": "invalid_light_result", "message": ""},
                )
            # 只有执行者实际交回的结果才算迟到，不能把本体合成的错误当成回复。
            if result.status != "cancelled":
                reply = result
            return result

        with record_scope(trace):
            task = asyncio.create_task(execute_capability())
        self.tasks[trace] = task
        deadline = asyncio.create_task(self.clock.sleep_until(deadline_at))
        cancelled = asyncio.create_task(token.wait())
        settled = False
        task_cancelled = False
        timeout_result = None
        stopped = False
        loop = asyncio.get_running_loop()
        cancel_child = child.cancel

        def stop_execution():
            nonlocal stopped
            if not stopped and not task.done():
                stopped = True
                task.cancel()

        def finish_timed(identifier, result, **options):
            finished = self.ledger.finish_invocation(identifier, result, **options)
            if isinstance(finished, ToolResult):
                # 事务已提交。按存储顺序投递，避免后续父取消先于等待者恢复。
                loop.call_soon_threadsafe(cancel_child, "deadline")
            return finished

        async def finish(result):
            if timeout_result is not None:
                # 单次截止已在宽限开始时结算，只审计实际迟到的结果。
                if result is reply:
                    await finalization.persist(self.ledger.finish_invocation, claim_id, result)
                return timeout_result
            options = {}
            if followup:
                options["deadline"] = deadline_at
                options["audit_late"] = result is reply
            elif scope and scope.worker_failed:
                options["worker_failed"] = True
            finished = await finalization.persist(
                finish_timed if timed_light else self.ledger.finish_invocation,
                claim_id,
                result,
                **options,
            )
            if isinstance(finished, ToolResult):
                return finished
            if isinstance(finished, str):
                token.cancel(finished)
                return cancelled_result(finished)
            if finished and isinstance(result, HostedToolResult):
                if result.first_frames or result.assets:
                    return result.model_copy(update={"invocation_id": claim_id})
            elif finished and result.assets:
                return HostedToolResult(**result.model_dump(mode="python"), invocation_id=claim_id)
            return result

        async def expire_execution():
            nonlocal timeout_result
            if timed_light and deadline_at < task_deadline:
                timeout_result = await finish(cancelled_result("deadline"))
            else:
                await expire()

        async def cancel_invocation():
            nonlocal settled
            if settled:
                return None
            settled = True
            stop_execution()

            async def finalize():
                result = await finish(cancelled_result(child.reason or "cancelled"))

                async def late():
                    try:
                        value = await task
                        if followup and value is not reply:
                            return
                    except asyncio.CancelledError:
                        # Cancellation can interrupt handoff after the channel validated the reply.
                        if not scope or scope.decoded is None:
                            return
                        value = scope.decoded
                        if followup and value.status == "cancelled":
                            return
                    except Exception:
                        return
                    await finalization.persist(self.ledger.finish_invocation, claim_id, value)

                finalization.track(background(late()))
                return result

            finalizer = finalization.track(background(finalize()))
            return await asyncio.shield(finalizer)

        async def wait_grace(expiring):
            await self.clock.sleep(self.grace)
            # 存储排队不能延长执行者的宽限。首因仍等真实事务返回。
            if expiring:
                stop_execution()

        self._execution_stops[task] = stop_execution
        try:
            done, _ = await asyncio.wait(
                {task, deadline, cancelled}, return_when=asyncio.FIRST_COMPLETED
            )
            if task not in done:
                expiring = (
                    deadline in done and (scope is not None or followup) and not token.cancelled
                )
                if deadline in done and not scope and not followup:
                    token.cancel("deadline")
                grace = asyncio.create_task(wait_grace(expiring))
                try:
                    if expiring:
                        try:
                            _, interrupted = await finish_cleanup(expire_execution())
                        except Exception:
                            finalization.track(task)
                            stop_execution()
                            raise
                        if interrupted:
                            raise asyncio.CancelledError
                    done, _ = await asyncio.wait({task, grace}, return_when=asyncio.FIRST_COMPLETED)
                    if stopped or task not in done:
                        return await cancel_invocation()
                finally:
                    grace.cancel()
                    await asyncio.gather(grace, return_exceptions=True)
            try:
                result = task.result()
            except asyncio.CancelledError:
                if not token.cancelled and timeout_result is None:
                    task_cancelled = True
                    await cancel_invocation()
                    raise
                result = cancelled_result(child.reason or "cancelled")
            except Exception as exc:
                result = ToolResult(
                    call_id=call.call_id,
                    status="error",
                    content="",
                    data={},
                    error={"code": type(exc).__name__, "message": ""},
                )
            settled = True
            return await finish(result)
        except asyncio.CancelledError:
            # task.result() 的取消仍由原有分支处理；这里只收尾外部取消。
            if not task_cancelled:
                await cancel_invocation()
            raise
        finally:
            self._execution_stops.pop(task)
            self.tasks.pop(trace, None)
            deadline.cancel()
            cancelled.cancel()
            try:
                await asyncio.gather(deadline, cancelled, return_exceptions=True)
            except asyncio.CancelledError:
                await cancel_invocation()
                raise

    def _existing(self, inv):
        r = self.ledger.get("record", inv["trace_id"])
        existing = dict(
            status="in_progress" if inv["status"] not in EXEC_TERMINAL else inv["status"],
            task_id=r["task_id"],
            result=inv["result"],
        )
        if inv.get("web_images"):
            from clytie.assets.web_cache import decode

            material = dict(
                inv["result"]["material"], images=[decode(item) for item in inv["web_images"]]
            )
            existing.update(
                result=dict(inv["result"], material=material),
                invocation_id=inv["invocation_id"],
                material_first_frames=inv["material_first_frames"],
                cached=True,
            )
        elif ((inv["result"] or {}).get("material") or {}).get("images"):
            existing.update(
                invocation_id=inv["invocation_id"],
                material_first_frames=inv["material_first_frames"],
            )
        elif (inv["result"] or {}).get("assets"):
            existing.update(invocation_id=inv["invocation_id"], material_first_frames=[])
        return existing

    async def seal(self, trace, status, intents=(), error=None):
        if any(i.kind == "react" and i.intent_id not in self._reaction_exceptions for i in intents):
            raise ValueError("record cannot react without a declared exception")
        await self.persist(trace, self.ledger.seal, trace, status, intents, error)
        await self.complete(trace)

    async def _sent(self, intent, receipt):
        self.emit(
            "reply.sent",
            dict(
                trace_id=intent.trace_id,
                conversation_id=intent.conversation_id,
                task_id=intent.task_id,
                intent_ids=[intent.intent_id],
            ),
        )

    def _complete_record(self, trace):
        with self.ledger.transaction():
            r = self.ledger.get("record", trace)
            if (
                r["exec_status"] not in EXEC_TERMINAL
                or r["delivery_status"] == "pending"
                or r["notified"]
            ):
                return None
            r["notified"] = True
            r["delivery_finished_at"] = self.ledger.now()
            self.ledger.put("record", trace, r)
            return r

    async def complete(self, trace):
        r = await self.persist(trace, self._complete_record, trace)
        if r is None:
            return
        if r["deadline"] and r["cancelled"] and trace in self.tokens:
            self.tokens[trace].cancel(cancellation_reason(r))
        self.task_slots.release(trace)
        self.log.info(
            "record.completed",
            trace_id=trace,
            task_id=r["task_id"],
            status=r["exec_status"],
            tool=r["tool"],
            model_calls=r.get("model_calls", 0),
            tool_rounds=r.get("tool_rounds", 0),
            rewritten=r.get("rewritten", False),
            outbound_categories=r.get("outbound_categories", []),
            **record_timings(r),
        )
        if r["kind"] != "task":
            return
        invocations = [
            i
            for i in await self.persist(trace, self.ledger.rows, "invocation")
            if i["trace_id"] == trace
        ]
        summary = TaskSummary(
            task_id=r["task_id"],
            trace_id=trace,
            tool=r["tool"],
            status="error" if r["exec_status"] == "interrupted" else r["exec_status"],
            actor_id=(r["requester"] or {}).get("actor_id"),
            origin=capability_origin(r),
            conversation_id=feed_conversation(r["channel_id"], r["scene"]).conversation_id
            if r.get("feed")
            else r["conversation_id"],
            scene=r["scene"],
            started_at=r["started_at"] or r["claimed_at"],
            finished_at=r["finished_at"],
            asset_ids=list(dict.fromkeys(a for i in invocations for a in i["asset_ids"])),
            error_code=(r["error"] or {}).get("code"),
        )
        success = r["exec_status"] == "ok"
        self.emit("task.completed" if success else "task.failed", dump(summary))
        await self.reactions.request(trace, "done" if success else "failed")
        if self.task_completed:
            await self.task_completed(summary)

    async def cancel(self, companion_id, actor, conversation_id, task_id=None, reply_to=None):
        if companion_id != self.ledger.companion_id or not conversation_id or actor is None:
            return "invalid_request"
        if (
            reply_to is None
            and task_id is not None
            and (not isinstance(task_id, str) or re.fullmatch(r"[0-9a-f]{8}", task_id) is None)
        ):
            return "invalid_request"
        target = await run_sync(
            self.ledger,
            self._cancel_target,
            actor,
            conversation_id,
            task_id,
            reply_to,
            _current_trace.get(),
            self.conversation_scenes.get(conversation_id, "public_group"),
        )
        if isinstance(target, str):
            return target
        trace = target["trace_id"]
        token = self.tokens.setdefault(trace, CancelToken())
        # 截止可能已提交，通知尚未到达。已终态记录只取消待交付内容。
        token.cancel(
            cancellation_reason(target)
            if target["exec_status"] not in EXEC_TERMINAL
            else "cancelled"
        )
        for intent in await self.persist(trace, self.ledger.intents, trace):
            if not intent["status_reaction"] and not self.delivery.group_started(intent):
                code = (
                    intent["error"]["code"]
                    if intent["status"] == "retry_wait" and intent["error"]
                    else "cancelled_before_send"
                )
                await self.persist(trace, self.ledger.fail_intent, intent["intent_id"], code)
                active = self.delivery.active_tokens.get(intent["intent_id"])
                if active:
                    active.cancel("cancelled")
        active_task = self.record_tasks.get(trace) or self.tasks.get(trace)
        if active_task is not None:
            # 独立执行器可能在用户宽限结束前已转入后台清理。保留同一次强停保护。
            stop = self._execution_stops.get(active_task, active_task.cancel)
            timer = asyncio.create_task(self.clock.sleep(self.grace))
            try:
                done, _ = await asyncio.wait(
                    {active_task, timer}, return_when=asyncio.FIRST_COMPLETED
                )
                if active_task not in done:
                    stop()
            finally:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)
        if target["exec_status"] not in EXEC_TERMINAL:
            await self.persist(
                trace,
                self.ledger.seal,
                trace,
                "cancelled",
                error={"code": "cancelled", "message": ""},
            )
        if target["exec_status"] == "pending" and trace in self.queued:
            self.queued[trace].cancel()
        await self.complete(trace)
        return "cancelled"

    def _cancel_target(self, actor, conversation_id, task_id, reply_to, current_trace, scene):
        target = None
        try:
            with self.ledger.transaction():
                target = self._cancel_target_in_transaction(
                    actor, conversation_id, task_id, reply_to, current_trace, scene
                )
            if isinstance(target, dict) and target["exec_status"] not in EXEC_TERMINAL:
                with self._reply_lock:
                    state = self._reply_cancellations.get(target["trace_id"])
                    if state and state.reason is None:
                        state.reason = cancellation_reason(target)
            return target
        except BaseException:
            # 提交或发布阶段异常时，仅有明确回滚证据才可继续。
            if isinstance(target, dict) and target["exec_status"] not in EXEC_TERMINAL:
                trace = target["trace_id"]
                rolled_back = False
                try:
                    rolled_back = not self.ledger.get("record", trace)["cancelled"]
                finally:
                    if not rolled_back:
                        with self._reply_lock:
                            if state := self._reply_cancellations.get(trace):
                                state.uncertain = True
            raise

    def _cancel_target_in_transaction(
        self, actor, conversation_id, task_id, reply_to, current_trace, scene
    ):
        records = [r for r in self.ledger.rows("record") if r["trace_id"] != current_trace]
        target = None
        if reply_to is not None:
            ref = dump(reply_to)
            inputs = [
                e
                for e in self.ledger.rows("inbound")
                if e.get("message") and e["message"]["ref"] == ref
            ]
            events = {e["event_id"] for e in inputs}
            traces = {e["merged_into"] for e in inputs if e.get("merged_into")}
            traces.update(r["trace_id"] for r in records if r["source_event_id"] in events)
            for intent in self.ledger.rows("intent"):
                if (
                    intent["channel_id"] != ref["channel_id"]
                    or intent["conversation_id"] != ref["conversation_id"]
                ):
                    continue
                if any(
                    a["intent_id"] == intent["intent_id"]
                    and a["receipt"]
                    and a["receipt"].get("platform_message_id") == ref["platform_message_id"]
                    for a in self.ledger.rows("attempt")
                ):
                    traces.add(intent["trace_id"])
            target = next((r for r in records if r["trace_id"] in traces), None)
        elif task_id:
            target = next((r for r in records if r["task_id"] == task_id), None)
        else:

            def own(r):
                return r["requester"] and r["requester"]["actor_id"] == actor.actor_id

            unfinished = [
                r
                for r in records
                if r["conversation_id"] == conversation_id
                and (r["exec_status"] not in EXEC_TERMINAL or r["delivery_status"] == "pending")
            ]
            tasks = [
                r for r in unfinished if r["kind"] == "task" and (actor.role == "owner" or own(r))
            ]
            queued = [r for r in unfinished if r["exec_status"] == "pending" and own(r)]
            target = (tasks or queued or [None])[-1]
        if target is None:
            return "not_found"
        current = self.ledger.get("record", current_trace) if current_trace else None
        scene = (
            current["scene"] if current and current["conversation_id"] == conversation_id else scene
        )
        if not visible(
            target,
            scene=scene,
            conversation_id=conversation_id,
            private_scenes=self.config.get("memory", {}).get("private_scenes", ["owner_private"]),
        ):
            return "not_found"
        trace = target["trace_id"]
        allowed = (
            actor.role == "owner"
            or target["requester"]
            and target["requester"]["actor_id"] == actor.actor_id
        )
        target = self.ledger.get("record", trace)
        self.ledger.audit(
            "cancel_requested", trace_id=trace, actor_id=actor.actor_id, allowed=bool(allowed)
        )
        if not allowed:
            return "denied"
        if target["exec_status"] in EXEC_TERMINAL and target["delivery_status"] != "pending":
            return "already_finished"
        target["cancelled"] = True
        self.ledger.put("record", trace, target)
        return target
