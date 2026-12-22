"""测试显式装配的执行入口；默认拒绝权限，不装配真实平台或模型。"""

import asyncio
import re
import sqlite3
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import uuid4

from clytie.backup.coordination import run_sync
from clytie.diagnostics import log_safely
from clytie.plugin_host import PluginFailure
from clytie.plugin_host.material_images import HostedToolResult, image_task_deadline, tool_deadline
from clytie.plugin_host.support import HostLog
from clytie.sdk import CancelToken
from clytie.sdk.types import BusEvent, Denial, Invocation, TaskSummary, ToolResult
from clytie.storage.owner import StorageBusy, StorageCancelled, StorageFailed

from .delivery import Delivery, OwnedFinalization
from .events import EventBus, background
from .feed import feed_conversation
from .ledger import EXEC_TERMINAL, ImageSealCancellation, ImageTaskWindow, dump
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


def _failure_type(error):
    # Match actual types, never names, attributes or the truth value of a cause.
    for kind, label in (
        (StorageBusy, "StorageBusy"),
        (StorageCancelled, "StorageCancelled"),
        (StorageFailed, "StorageFailed"),
        (sqlite3.DatabaseError, "DatabaseError"),
        (TimeoutError, "TimeoutError"),
        (ValueError, "ValueError"),
        (PluginFailure, "PluginFailure"),
        (asyncio.CancelledError, "CancelledError"),
    ):
        if issubclass(type(error), kind):
            return label
    return "other"


class ImageSealFailure(RuntimeError):
    """An uncertain registration or terminal write must not trigger a fallback."""


@dataclass
class _SearchAcceptance:
    """Loop-local result of the first search feedback, even after record cleanup."""

    window: ImageTaskWindow
    deadline_rejected: bool = False
    registration_failed: bool = False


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
        self.image_tasks = {}
        self.subscribers, self.events, self.tokens, self.tasks = [], [], {}, {}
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
            self.task_slots.cancel_wait(trace)
            if state["executing"]:
                state["task"].cancel()
                return True
            return False

        follow = operation.follow if finalization is not None else operation.run

        from clytie.assets.store import web_writes

        async def invoke():
            with web_writes():
                return await execute_owned()

        async def execute_owned():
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
                returned = True
                return result
            finally:
                # Standalone calls have no submitted record worker to unwind.
                if (
                    (not returned or state["cancelled"])
                    and state.get("enrolled")
                    and trace not in self.queued
                ):
                    self.task_slots.release(trace)

        return await follow(invoke(), cancel=cancel)

    def report_failure(self, name, trace, error, **fields):
        log_safely(self.log.error, name, trace_id=trace, error_type=_failure_type(error), **fields)

    async def _acquire_task_slot(self, trace, grant, token, state, finalization, search):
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
        try:
            acquired = await finalization.persist(
                self.ledger.acquire_task_slot, trace, *grant.result()
            )
        except Exception as exc:
            if search:
                self.report_failure(
                    "task.slot_write_failed", trace, exc, operation="acquire_task_slot"
                )
            raise
        if not acquired:
            self.task_slots.release(trace)
        return acquired

    async def _accept_search(self, trace, window, feedback, acquisition, finalization, state):
        # Feedback can finish while still queued. Only join after leaving the
        # registration lane, never from inside a storage command.
        acceptance = _SearchAcceptance(window)
        try:
            await self.reactions.request(trace, "accepted", finalization=finalization)
            if feedback is not None:
                await feedback(acceptance=acceptance)
        except BaseException as feedback_error:
            self.task_slots.cancel_wait(trace)
            # Even a completed slot task can have failed. Preserve the original
            # feedback exception (in particular an uncertain registration).
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(acquisition)
            if (
                state["cancelled"]
                and not acceptance.registration_failed
                and isinstance(feedback_error, Exception)
            ):
                self.report_failure("task.feedback_failed", trace, feedback_error)
            raise

        acquired = await asyncio.shield(acquisition)
        if not acquired:
            state["cancelled"] = True
        elif acceptance.deadline_rejected:
            window.token.cancel("deadline")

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
        key = capability.idempotency_key(call, invocation)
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
        plan = await capability.prepare(call, invocation)
        if isinstance(plan, Denial):
            return plan
        if state["cancelled"]:
            return ToolResult(
                call_id=call.call_id,
                status="cancelled",
                content="",
                data={},
                error={"code": "cancelled", "message": ""},
            )
        image_task = getattr(capability, "image_task", False)
        if image_task and (denial := recheck()):
            return denial
        default = self.config.get("tasks", {}).get("default_deadline_seconds", 600)
        seconds = timeout_s or default
        if seconds > self.max_task_seconds:
            self.log.warning("task.timeout_capped", tool=call.tool)
        timeout = min(default if image_task else seconds, self.max_task_seconds)
        claim_id = uuid4().hex
        inv, first = await finalization.persist(
            self.ledger.claim_invocation,
            trace,
            plugin_id,
            call,
            key,
            timeout=timeout,
            invocation_id=claim_id,
            schema=schema or {},
            proactive_limit=proactive_limit,
            light=light and not image_task,
        )
        if inv is None:
            return Denial(
                reason_code="proactive_limit", message_for_model="今天主动用这个能力的次数用完了"
            )

        if inv["invocation_id"] != claim_id:
            return await finalization.persist(self._existing, inv)
        token = self.tokens.setdefault(trace, CancelToken())
        if first:
            window = None
            if image_task:
                window = self.image_tasks[trace] = ImageTaskWindow(self.clock, token, timeout)
            self.queue.release(r["conversation_id"], self.queued.get(trace))
            grant = self.task_slots.request(
                trace, invocation.actor, stamp=window.grant if window else None
            )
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
                    self._acquire_task_slot(
                        trace, grant, token, state, finalization, window is not None
                    )
                )
            )
            if window is not None:
                await self._accept_search(
                    trace, window, on_accepted, acquisition, finalization, state
                )
            else:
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
        if state["cancelled"] or token.cancelled:
            result = ToolResult(
                call_id=call.call_id,
                status="cancelled",
                content="",
                data={},
                error={"code": "cancelled", "message": ""},
            )
            await finalization.persist(self.ledger.finish_invocation, inv["invocation_id"], result)
            return result
        invocation = Invocation.model_validate({**dump(invocation), "task_id": r["task_id"]})
        state["task"] = asyncio.current_task()
        state["executing"] = True

        child = token.child()
        image_record = trace in self.image_tasks
        redact_late = image_record or getattr(capability, "web_source", False)

        async def execute_capability():
            if first and queued or image_task:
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
            if image_record:
                if remaining <= 0:
                    child.cancel("deadline")
                child.raise_if_cancelled()
            binding = tool_deadline.set(self.clock.monotonic() + remaining)
            guard = image_task_deadline.set(deadline_at if image_record else None)
            try:
                result = await capability.execute(plan, invocation, child)
            finally:
                image_task_deadline.reset(guard)
                tool_deadline.reset(binding)
            if light and result.assets:
                return ToolResult(
                    call_id=call.call_id,
                    status="error",
                    content="",
                    data={},
                    error={"code": "invalid_light_result", "message": ""},
                )
            return result

        deadline_at = (
            datetime.fromisoformat(r["deadline"])
            if r["deadline"]
            else datetime.fromisoformat(inv["claimed_at"])
            + timedelta(seconds=min(seconds, self.max_task_seconds))
        )
        # A page timeout must not cancel the record's token or extend its deadline.
        record_end = deadline_at
        if image_record:
            tool_end = self.clock.now() + timedelta(seconds=seconds)
            deadline_at = min(tool_end, record_end)
        with record_scope(trace):
            task = asyncio.create_task(execute_capability())
        self.tasks[trace] = task
        deadline = asyncio.create_task(self.clock.sleep_until(deadline_at))
        cancelled = asyncio.create_task(token.wait())
        settled = False
        task_cancelled = False

        async def cancel_invocation(*, timed_out=False):
            nonlocal settled
            if settled:
                return None
            settled = True
            if image_record:
                child.cancel("deadline" if timed_out else token.reason or "cancelled")
            if not task.done():
                task.cancel()
            result = ToolResult(
                call_id=call.call_id,
                status="error" if timed_out else "cancelled",
                content="本次工具调用超时" if timed_out else "",
                data={},
                error={
                    "code": "timeout" if timed_out else token.reason or "cancelled",
                    "message": "",
                },
            )

            async def finalize():
                await finalization.persist(
                    self.ledger.finish_invocation, inv["invocation_id"], result
                )

                async def late():
                    try:
                        value = await task
                    except (Exception, asyncio.CancelledError):
                        return
                    await finalization.persist(
                        self.ledger.finish_invocation,
                        inv["invocation_id"],
                        value,
                        **({"redact_late": True} if redact_late else {}),
                    )

                finalization.track(background(late()))

            finalizer = finalization.track(background(finalize()))
            await asyncio.shield(finalizer)
            return result

        try:
            done, _ = await asyncio.wait(
                {task, deadline, cancelled}, return_when=asyncio.FIRST_COMPLETED
            )
            if image_record and (self.clock.now() >= deadline_at or token.cancelled):
                # A completion in the same tick, or during grace, is already late.
                if self.clock.now() >= record_end:
                    token.cancel("deadline")
                child.cancel(token.reason or "deadline")
                if not task.done():
                    # Cleanup has its own grace even when the record expires
                    # first. A tool already in grace never gets a second one.
                    until = self.clock.now() + timedelta(seconds=self.grace)

                    async def cleanup_deadline():
                        if not token.cancelled and record_end < until:
                            await self.clock.sleep_until(record_end)
                            token.cancel("deadline")
                        await self.clock.sleep_until(until)

                    grace = asyncio.create_task(cleanup_deadline())
                    try:
                        await asyncio.wait({task, grace}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        grace.cancel()
                        await asyncio.gather(grace, return_exceptions=True)
                if self.clock.now() >= record_end:
                    token.cancel("deadline")
                return await cancel_invocation(timed_out=not token.cancelled)
            if task not in done:
                if deadline in done:
                    token.cancel("deadline")
                grace = asyncio.create_task(self.clock.sleep(self.grace))
                try:
                    done, _ = await asyncio.wait({task, grace}, return_when=asyncio.FIRST_COMPLETED)
                    if task not in done:
                        return await cancel_invocation()
                finally:
                    grace.cancel()
                    await asyncio.gather(grace, return_exceptions=True)
            try:
                result = task.result()
            except asyncio.CancelledError:
                if not token.cancelled:
                    task_cancelled = True
                    await cancel_invocation()
                    raise
                result = ToolResult(
                    call_id=call.call_id,
                    status="cancelled",
                    content="",
                    data={},
                    error={"code": token.reason or "cancelled", "message": ""},
                )
            except Exception as exc:
                # Platform checks can raise outside the plugin host's wrapper.
                web_check = image_task or getattr(capability, "share_check", None) is not None
                code = _failure_type(exc) if web_check else type(exc).__name__
                result = ToolResult(
                    call_id=call.call_id,
                    status="error",
                    content="",
                    data={},
                    error={"code": code, "message": ""},
                )
            settled = True
            finished = await finalization.persist(
                self.ledger.finish_invocation,
                inv["invocation_id"],
                result,
                redact_late=redact_late,
                web_images_shareable=bool(
                    getattr(capability, "web_shareable", False) and not token.cancelled
                ),
            )
            if (
                finished
                and isinstance(result, HostedToolResult)
                and (result.first_frames or result.assets)
            ):
                result = result.model_copy(update={"invocation_id": inv["invocation_id"]})
            elif finished and result.assets:
                result = HostedToolResult(
                    **result.model_dump(mode="python"), invocation_id=inv["invocation_id"]
                )
            return result
        except asyncio.CancelledError:
            # task.result() 的取消仍由原有分支处理；这里只收尾外部取消。
            if not task_cancelled:
                await cancel_invocation()
            raise
        finally:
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
        if ((inv["result"] or {}).get("material") or {}).get("images"):
            existing.update(
                invocation_id=inv["invocation_id"],
                material_first_frames=inv["material_first_frames"],
            )
        elif (inv["result"] or {}).get("assets"):
            existing.update(invocation_id=inv["invocation_id"], material_first_frames=[])
        return existing

    def business_registration(self, trace, *, task_ack=False, acceptance=None):
        # Hold this trace's live window through preparation and lane waits.
        # Cancellation may complete the record before the callback runs.
        window = acceptance.window if acceptance is not None else self.image_tasks.get(trace)
        write = self.ledger.register_intents
        if window:
            write = partial(write, image_window=window)

        async def register(intents):
            try:
                outcome = await self.persist(trace, write, trace, intents, task_ack=task_ack)
            except Exception as exc:
                if not window:
                    raise
                if acceptance is not None:
                    acceptance.registration_failed = True
                self.report_failure(
                    "task.feedback_failed" if task_ack else "agent.seal_failed",
                    trace,
                    exc,
                    operation="register_intents",
                )
                raise ImageSealFailure("image task registration failed") from exc
            if isinstance(outcome, ImageSealCancellation):
                if acceptance is not None and outcome is ImageSealCancellation.DEADLINE:
                    # This veto only decides this batch. A failed slot write
                    # still has to reach the record's error path.
                    acceptance.deadline_rejected = True
                else:
                    window.token.cancel(outcome.value)
                return False
            return True

        return register

    async def seal(
        self, trace, status, intents=(), error=None, *, web_sources=None, web_guarded=()
    ):
        if any(i.kind == "react" and i.intent_id not in self._reaction_exceptions for i in intents):
            raise ValueError("record cannot react without a declared exception")
        window = self.image_tasks.get(trace)
        seal = self.ledger.seal
        if window:
            # Only live control state is shared. Business arguments still pass through
            # the storage handle's snapshot, including each intent and its sources.
            seal = partial(seal, image_window=window)
        operation = "seal"
        try:
            outcome = await self.persist(
                trace,
                seal,
                trace,
                status,
                intents,
                error,
                web_sources=web_sources,
                web_guarded=web_guarded,
            )
            if isinstance(outcome, ImageSealCancellation):
                # Cancellation is durable now. Only touch asyncio on this loop.
                window.token.cancel(outcome.value)
            operation = "complete"
            await self.complete(trace)
        except Exception as exc:
            if not window:
                raise
            self.report_failure("agent.seal_failed", trace, exc, operation=operation)
            raise ImageSealFailure("image task finalization failed") from exc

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
        self.image_tasks.pop(trace, None)
        self.task_slots.release(trace)
        log_safely(
            self.log.info,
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
        token.cancel("cancelled")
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
            timer = asyncio.create_task(self.clock.sleep(self.grace))
            try:
                done, _ = await asyncio.wait(
                    {active_task, timer}, return_when=asyncio.FIRST_COMPLETED
                )
                if active_task not in done:
                    active_task.cancel()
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
        with self.ledger.transaction():
            return self._cancel_target_in_transaction(
                actor, conversation_id, task_id, reply_to, current_trace, scene
            )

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
