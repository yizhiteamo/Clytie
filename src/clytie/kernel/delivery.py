"""持久化发送尝试之后才调用已注入的平台；unknown 永不重发。"""

import asyncio
from contextlib import ExitStack, nullcontext
from datetime import datetime
from weakref import WeakValueDictionary

from clytie.assets.store import model_image_access
from clytie.backup.coordination import run_sync
from clytie.diagnostics import log_safely
from clytie.sdk import CancelToken
from clytie.sdk.types import DeliveryIntent, Receipt
from clytie.storage.finalization import finalizer_scope, release_finalizer, reserve_finalizer

from .events import background
from .feed import FeedIntent
from .ledger import INTENT_TERMINAL, AttemptRejected


class OwnedFinalization:
    """一个执行器及其迟到结果共享收尾容量，持久命令逐个完成。"""

    def __init__(self, delivery):
        self.delivery = delivery
        self.token = reserve_finalizer(delivery.ledger)
        self.tasks = set()
        self.lock = asyncio.Lock()
        self.failed = False
        self.leases = 1
        self.released = False
        self._completion_callbacks = []

    def on_complete(self, callback):
        if self.released:
            callback()
        else:
            self._completion_callbacks.append(callback)

    def release(self):
        """交回根责任；已开始的提交和迟到执行器继续持有凭证。"""
        if self.leases:
            self.leases -= 1
        self._release_if_complete()

    def _release_if_complete(self):
        if not self.released and not self.leases and not self.tasks and not self.failed:
            release_finalizer(self.token, executor_finished=True, obligations_complete=True)
            self.released = True
            for callback in self._completion_callbacks:
                callback()
            self._completion_callbacks.clear()

    def track(self, task):
        if task in self.tasks:
            return task
        self.tasks.add(task)
        self.delivery.background.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task):
        self.tasks.discard(task)
        self.delivery.background.discard(task)
        if not task.cancelled():
            task.exception()  # 后台失败仍由原等待者传播，不产生未领取异常。
        self._release_if_complete()

    def read(self, function, *args, **kwargs):
        """观察性读取仍占原凭证；读取异常本身没有待确认的写入。"""
        return self._command(False, function, args, kwargs)

    def persist(self, function, *args, _on_failure=None, **kwargs):
        return self._command(True, function, args, kwargs, _on_failure)

    async def _command(self, writing, function, args, kwargs, on_failure=None):
        async def command():
            async with self.lock:
                try:
                    with finalizer_scope(self.token):
                        return await run_sync(self.delivery.ledger, function, *args, **kwargs)
                except BaseException as exc:
                    if writing:
                        self.failed = True
                    # Only the command knows the outcome after its waiter leaves.
                    if on_failure is not None:
                        on_failure(exc)
                    raise

        return await asyncio.shield(self.track(asyncio.create_task(command())))

    async def run(self, coroutine, *, cancel=None):
        try:
            return await self.follow(coroutine, cancel=cancel)
        finally:
            self.release()

    async def follow(self, coroutine, *, cancel=None):
        """子执行器借用同一责任；其结束不交回父记录的根 lease。"""
        task = self.track(asyncio.create_task(coroutine))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if cancel is None:
                task.cancel()
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    pass
            else:
                if cancel():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        pass
            raise


def intent_value(row):
    model = FeedIntent if row["kind"] == "feed" else DeliveryIntent
    return model.model_validate({k: v for k, v in row.items() if k in model.model_fields})


class ConversationDelivery:
    def __init__(self):
        self.register = asyncio.Lock()
        self.send = asyncio.Lock()


class Delivery:
    def __init__(
        self,
        ledger,
        clock,
        channels,
        *,
        config=None,
        grace=5,
        on_sent=None,
        on_complete=None,
        log=None,
    ):
        self.ledger, self.clock, self.channels = ledger, clock, channels
        self.config = config or {}
        retry = self.config.get("retry", {})
        self.max_attempts = retry.get("max_attempts", 3)
        self.backoff = retry.get("backoff_seconds", [2, 5])
        self.window = retry.get("window_seconds", 60)
        self.group_max = self.config.get("group_max_seconds", 60)
        self.grace = grace
        self.on_sent, self.on_complete = on_sent, on_complete
        self.groups, self.background = {}, set()
        self._locks = {}
        self._conversations = WeakValueDictionary()
        self.active_tokens = {}
        self.log = log
        self.silence_event = asyncio.Event()
        self.session_ending = False
        self.channel_errors = {}
        self.workers = set()
        self.admission = None
        self.feed_config = None
        self.share_guard = None
        self.web_selections = {}
        self.feed_platform_plugin = None
        self.safety_belt = None

    @property
    def silenced(self):
        return self.silence_event.is_set()

    @silenced.setter
    def silenced(self, on):
        if on:
            self.silence_event.set()
        else:
            self.silence_event.clear()

    async def _record_receipt(self, finalization, intent_id, n, receipt, *, retry=False):
        if self.safety_belt is None:
            return await finalization.persist(
                self.ledger.record_receipt, intent_id, n, receipt, retry=retry
            )
        fresh, trip = await finalization.persist(
            self.safety_belt.record_receipt, intent_id, n, receipt, retry=retry
        )
        if trip is not None:
            self.safety_belt.notify(trip)
        return fresh

    async def persist(self, function, *args, **kwargs):
        """收据/执行结果一旦到达，取消调用者也不能丢弃等待提交的结果。"""
        task = background(run_sync(self.ledger, function, *args, **kwargs))
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return await asyncio.shield(task)

    def _receipt(self, intent, status, code):
        return Receipt(
            intent_id=intent.intent_id,
            status=status,
            at=self.clock.now(),
            error={"code": code, "message": ""},
        )

    def group_started(self, row):
        split = row.get("split")
        return split and (row["trace_id"], split["group_id"]) in self.groups

    @staticmethod
    def _text_split(intent, web):
        return intent.split is not None and not web and all(p.type == "text" for p in intent.parts)

    def asset_valid(self, intent, channel):
        features = channel.features()
        image_count = image_bytes = 0
        for part in intent.parts:
            if part.type not in {"image", "audio", "video", "file"}:
                continue
            limit = features.media_limits.get(part.type)
            if not limit or part.asset is None:
                return False
            if (
                part.asset.size > limit["max_bytes"]
                or part.asset.media_type not in limit["formats"]
            ):
                return False
            if part.type == "image":
                image_count += 1
                image_bytes += part.asset.size
                if (
                    intent.kind != "feed"
                    and (
                        image_count > features.max_images_per_message
                        or image_bytes > limit["max_bytes"]
                    )
                ) or (
                    intent.kind == "feed"
                    and (features.feed is None or image_count > features.feed.max_images)
                ):
                    return False
        return True

    async def _call(
        self,
        intent,
        channel,
        token,
        cutoff,
        n,
        finalization,
        receipt_recorded,
        web=False,
    ):
        admission_pending = self.admission is not None

        async def invoke():
            nonlocal admission_pending
            blocked = self._blocked(intent.channel_id)
            if blocked:
                return self._receipt(intent, "failed", blocked)
            if intent.kind == "feed":
                if not self.feed_allowed(intent.channel_id, intent.visibility):
                    return self._receipt(intent, "failed", "not_admitted")
                admission_pending = False
                if intent.delete_target:
                    return await channel.delete_feed(intent.intent_id, intent.post_id, token)
                text = "".join(p.text for p in intent.parts if p.type == "text")
                images = [p.asset for p in intent.parts if p.type == "image"]
                features = channel.features().feed
                if len(text) > min(features.max_chars, self.feed_config["max_chars"]):
                    return self._receipt(intent, "failed", "feed_too_long")
                if len(images) > features.max_images:
                    return self._receipt(intent, "failed", "unsupported_media")
                plugin = self.feed_platform_plugin if intent.context_images else None
                grant = (
                    model_image_access(intent.companion_id, plugin, images)
                    if plugin
                    else nullcontext()
                )
                with grant:
                    receipt = await channel.post_feed(
                        intent.intent_id, text, images, intent.visibility, token
                    )
                if receipt.status == "sent" and not receipt.platform_message_id:
                    return self._receipt(intent, "unknown", "missing_post_id")
                return receipt
            inbound = None
            if self.admission is not None:
                record = await finalization.persist(self.ledger.get, "record", intent.trace_id)
                if record.get("feed_share_of"):
                    reason = await self.share_guard(intent) if self.share_guard else "not_admitted"
                    if reason or token.cancelled:
                        return self._receipt(intent, "failed", reason or "not_admitted")
                else:
                    inbound = await finalization.read(self.ledger.source_inbound, record)
                    if (
                        not await self.admission.allows_delivery_checked(intent, inbound)
                        or token.cancelled
                    ):
                        return self._receipt(intent, "failed", "not_admitted")
            selection = self.web_selections.get(intent.trace_id)
            guarded = selection and intent.intent_id in selection.guarded
            # begin_attempt has committed, including for the very first segment.
            # Ordinary text now has its own budget. Attachments never inherit it.
            if guarded and self._text_split(intent, web):
                if self.clock.monotonic() >= cutoff:
                    return self._receipt(intent, "failed", "group_timeout")
                if not selection.scope.still_admitted():
                    return self._receipt(intent, "failed", "not_admitted")
                guarded = False
            if guarded:
                # Until the final gate opens, no platform call can have started.
                admission_pending = True
                if not await selection.allow_send(intent, finalization):
                    return self._receipt(intent, "failed", "not_admitted")
                if self.admission and not await self.admission.allows_delivery_checked(
                    intent, inbound
                ):
                    return self._receipt(intent, "failed", "not_admitted")
                record, sources = await finalization.read(selection.delivery_state, intent.trace_id)
                if not selection.can_share(sources):
                    selection.failed = True
                    return self._receipt(intent, "failed", "not_admitted")
                if (
                    token.cancelled
                    or self.clock.monotonic() >= cutoff
                    or self._record_cancelled(record)
                ):
                    return self._receipt(intent, "failed", "cancelled_before_send")
            elif web:
                return self._receipt(intent, "failed", "not_admitted")
            if blocked := self._blocked(intent.channel_id):
                return self._receipt(intent, "failed", blocked)
            function = channel.react if intent.kind == "react" else channel.send
            with ExitStack() as access:
                if guarded:
                    with selection.scope.reads.lock:
                        if not selection.current(sources):
                            selection.failed = True
                            return self._receipt(intent, "failed", "not_admitted")
                        if intent.intent_id in selection.sources:
                            access.enter_context(selection.grant(intent, token))
                admission_pending = False
                return await function(intent, token)

        task = asyncio.create_task(invoke())
        timer = asyncio.create_task(self.clock.sleep(max(0, cutoff - self.clock.monotonic())))
        cancelled = asyncio.create_task(token.wait())
        self.active_tokens[intent.intent_id] = token
        try:
            done, _ = await asyncio.wait(
                {task, timer, cancelled}, return_when=asyncio.FIRST_COMPLETED
            )
            if task not in done:
                token.cancel("deadline")
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)
                timer = asyncio.create_task(self.clock.sleep(self.grace))
                done, _ = await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
                if task not in done:

                    async def collect_late():
                        try:
                            result = await task
                        except (Exception, asyncio.CancelledError):
                            return
                        await receipt_recorded.wait()
                        await self._record_receipt(finalization, intent.intent_id, n, result)

                    finalization.track(background(collect_late()))
                    if admission_pending:
                        return self._receipt(intent, "failed", "not_admitted")
                    return self._receipt(intent, "unknown", "receipt_timeout")
            try:
                return task.result()
            except (Exception, asyncio.CancelledError):
                if admission_pending:
                    return self._receipt(intent, "failed", "not_admitted")
                return self._receipt(intent, "unknown", "channel_exception")
        finally:
            self.active_tokens.pop(intent.intent_id, None)
            timer.cancel()
            cancelled.cancel()
            await asyncio.gather(timer, cancelled, return_exceptions=True)

    def _cancelled(self, row):
        return self._record_cancelled(self.ledger.get("record", row["trace_id"]))

    def _record_cancelled(self, r, *, now=None):
        return r["cancelled"] or bool(
            r["deadline"] and (now or self.clock.now()) >= datetime.fromisoformat(r["deadline"])
        )

    async def send_one(self, intent_id, *, finalization=None, allow_retry=True):
        async def send():
            async with self._locks.setdefault(intent_id, asyncio.Lock()):
                return await self._send_one(intent_id, operation, allow_retry=allow_retry)

        operation = finalization or OwnedFinalization(self)

        def cancel():
            token = self.active_tokens.get(intent_id)
            if token is not None:
                token.cancel("cancelled")

        follow = operation.follow if finalization is not None else operation.run
        return await follow(send(), cancel=cancel)

    async def _send_one(self, intent_id, finalization, *, allow_retry):
        row = await finalization.persist(self.ledger.get, "intent", intent_id)
        if row["status"] in INTENT_TERMINAL:
            return row["status"]
        intent = intent_value(row)
        if intent.kind == "feed" and not self.feed_allowed(intent.channel_id, intent.visibility):
            await finalization.persist(self.ledger.fail_intent, intent_id, "not_admitted")
            return "failed"
        channel = self.channels[intent.channel_id]
        if not self.asset_valid(intent, channel):
            await finalization.persist(self.ledger.fail_intent, intent_id, "asset_rejected")
            return "failed"
        group = (intent.trace_id, intent.split.group_id) if intent.split else None
        while True:
            row = await finalization.persist(self.ledger.get, "intent", intent_id)
            if row["status"] in INTENT_TERMINAL:
                return row["status"]
            if (
                self.silenced
                or self.session_ending
                or self.channel_errors.get(intent.channel_id) == "auth_invalid"
            ):
                await finalization.persist(
                    self.ledger.fail_intent,
                    intent_id,
                    "silenced"
                    if self.silenced
                    else "shutdown_before_send"
                    if self.session_ending
                    else "auth_invalid",
                )
                return "failed"
            started = self.group_started(row)
            if (
                not row["status_reaction"]
                and not started
                and await finalization.persist(self._cancelled, row)
            ):
                await finalization.persist(
                    self.ledger.fail_intent,
                    intent_id,
                    (row["error"] or {}).get("code", "cancelled_before_send"),
                )
                return "failed"
            if intent.not_before and self.clock.now() < intent.not_before:
                seconds = (intent.not_before - self.clock.now()).total_seconds()
                if started:
                    seconds = min(seconds, max(0, self.groups[group][0] - self.clock.monotonic()))
                await self.clock.sleep(seconds)
                row = await finalization.persist(self.ledger.get, "intent", intent_id)
                if row["status"] in INTENT_TERMINAL:
                    return row["status"]
            if started and self.clock.monotonic() >= self.groups[group][0]:
                await finalization.persist(self.ledger.fail_intent, intent_id, "group_timeout")
                return "failed"
            if (
                not row["status_reaction"]
                and not started
                and await finalization.persist(self._cancelled, row)
            ):
                await finalization.persist(
                    self.ledger.fail_intent, intent_id, "cancelled_before_send"
                )
                return "failed"
            first = self.clock.monotonic()
            previous = [
                a
                for a in await finalization.persist(self.ledger.rows, "attempt")
                if a["intent_id"] == intent_id
            ]
            if previous:
                first -= (
                    self.clock.now() - datetime.fromisoformat(previous[0]["started_at"])
                ).total_seconds()
            if previous and self.clock.monotonic() >= first + self.window:
                await finalization.persist(self.ledger.fail_intent, intent_id, row["error"]["code"])
                return "failed"
            web = bool(row.get("web_image_sources"))
            # Authorize the selection before committing to the text group.
            # This does not grant access to any image.
            selection = self.web_selections.get(intent.trace_id)
            authorized = True
            if (
                not started
                and selection
                and intent_id in selection.guarded
                and self._text_split(intent, web)
            ):
                authorized = await selection.allow_send(intent, finalization)
            status, n = await finalization.persist(self._begin_attempt, intent_id, authorized)
            if status == "selection_revoked":
                selection.failed = True
                return "failed"
            if status is not None:
                return status
            cutoff, token = self.groups[group] if group else (first + self.window, CancelToken())
            receipt_recorded = asyncio.Event()
            blocked = self._blocked(intent.channel_id)
            if blocked:
                receipt = self._receipt(intent, "failed", blocked)
            else:
                receipt = await self._call(
                    intent,
                    channel,
                    token,
                    cutoff,
                    n,
                    finalization,
                    receipt_recorded,
                    web=web,
                )
            if receipt.intent_id != intent_id and self.log:
                log_safely(
                    self.log.warning, "delivery.receipt_mismatch", intent_id=intent_id, attempt=n
                )
            if receipt.error and receipt.error.code in {"auth_invalid", "quota_exhausted"}:
                self.channel_errors[intent.channel_id] = receipt.error.code
            delay = self.backoff[min(n - 1, len(self.backoff) - 1)] if self.backoff else 0
            retry = (
                allow_retry
                and not row["status_reaction"]
                and receipt.intent_id == intent_id
                and receipt.status == "failed"
                and receipt.error
                and receipt.error.code in {"transient", "rate_limited"}
                and n < self.max_attempts
                and self.clock.monotonic() + delay < first + self.window
                and self.clock.monotonic() + delay < cutoff
                and (group or not await finalization.persist(self._cancelled, row))
            )
            fresh = await self._record_receipt(
                finalization, intent_id, n, receipt, retry=bool(retry)
            )
            receipt_recorded.set()
            if (
                fresh
                and receipt.intent_id == intent_id
                and receipt.status == "sent"
                and self.on_sent
                and intent.kind != "feed"
            ):
                await self.on_sent(intent, receipt)
            if not retry:
                return (await finalization.persist(self.ledger.get, "intent", intent_id))["status"]
            await self.clock.sleep(delay)

    async def deliver(
        self,
        trace,
        *,
        finalization=None,
        task_ack=False,
        intents=(),
        register=None,
        on_unregistered=None,
    ):
        operation = finalization or OwnedFinalization(self)
        follow = operation.follow if finalization is not None else operation.run
        return await follow(
            self._owned_deliver(trace, operation, task_ack, intents, register, on_unregistered),
            cancel=lambda: None,
        )

    async def _owned_deliver(
        self, trace, finalization, task_ack, intents, register, on_unregistered=None
    ):
        task = asyncio.current_task()
        self.workers.add(task)
        try:
            if intents:
                route = (intents[0].channel_id, intents[0].conversation_id)
            else:
                record = await finalization.read(self.ledger.get, "record", trace)
                route = (record["channel_id"], record["conversation_id"])
            lane = self._conversations.setdefault(route, ConversationDelivery())
            async with lane.register:
                # Only this protected worker knows if it exited before starting
                # registration. Its caller may simply have stopped waiting.
                on_unregistered = None
                if register is not None and await register() is False:
                    return {}
                # Enqueue in registration order. Later groups can persist their intents
                # while an earlier split waits for its next not_before.
                sending = finalization.track(
                    asyncio.create_task(self._deliver(lane, trace, finalization, task_ack))
                )
            outcomes = await sending
            if self.on_complete and not task_ack:
                await self.on_complete(trace)
            return outcomes
        except BaseException:
            if on_unregistered is not None:
                await on_unregistered()
            raise
        finally:
            self.workers.discard(task)

    async def _deliver(self, lane, trace, finalization, task_ack):
        async with lane.send:
            rows = await finalization.read(self.ledger.intents, trace)
            return await self._send_groups(rows, finalization, task_ack)

    async def _send_groups(self, rows, finalization, task_ack):
        groups = {}
        for r in rows:
            if r["status_reaction"]:
                continue
            key = r["split"]["group_id"] if r["split"] else r["intent_id"]
            groups.setdefault(key, []).append(r)
        outcomes = {}
        for group in groups.values():
            group.sort(key=lambda r: r["split"]["index"] if r["split"] else 0)
            stopped = None
            for row in group:
                if stopped:
                    await finalization.persist(self.ledger.fail_intent, row["intent_id"], stopped)
                    continue
                status = await self.send_one(
                    row["intent_id"], finalization=finalization, allow_retry=not task_ack
                )
                outcomes[row["intent_id"]] = status
                if status == "unknown":
                    stopped = "skipped_after_unknown"
                elif status == "failed":
                    error = (
                        await finalization.persist(self.ledger.get, "intent", row["intent_id"])
                    )["error"]
                    stopped = (
                        error["code"]
                        if error
                        and error["code"]
                        in {
                            "group_timeout",
                            "cancelled_before_send",
                            "silenced",
                            "shutdown_before_send",
                            "auth_invalid",
                        }
                        else "skipped_after_failure"
                    )
        return outcomes

    def feed_allowed(self, channel_id, visibility):
        config = self.feed_config
        if (
            self.admission is None
            or self.admission.mode not in {"registered", "owner_present"}
            or not config
            or config["account"] != channel_id
            or self._blocked(channel_id)
        ):
            return False
        channel = self.channels.get(channel_id)
        features = channel.features().feed if channel else None
        return features is not None and visibility in features.visibilities

    def _blocked(self, channel_id):
        return (
            "silenced"
            if self.silenced
            else "shutdown_before_send"
            if self.session_ending
            else "auth_invalid"
            if self.channel_errors.get(channel_id) == "auth_invalid"
            else None
        )

    def _begin_attempt(self, intent_id, authorized):
        row = self.ledger.get("intent", intent_id)
        started = self.group_started(row)
        if row["status"] in INTENT_TERMINAL:
            return row["status"], None
        if not row["status_reaction"] and not started and self._cancelled(row):
            self.ledger.fail_intent(intent_id, "cancelled_before_send")
            return "failed", None
        split = row.get("split")
        blocked = self._blocked(row["channel_id"])
        if blocked:
            self.ledger.fail_intent(intent_id, blocked)
            return "failed", None
        with ExitStack() as commit:
            first = (
                split
                and not started
                and self._text_split(intent_value(row), row.get("web_image_sources"))
            )

            def prepare():
                record = self.ledger.get("record", row["trace_id"])
                selection = self.web_selections.get(row["trace_id"])
                caption = selection if selection and intent_id in selection.guarded else None
                pinned = caption.pin_caption(commit) if caption and authorized else None

                def check():
                    # No I/O or waits inside the storage owner's commit decision.
                    now = self.clock.now()
                    if self._record_cancelled(record, now=now):
                        raise AttemptRejected("cancelled_before_send")
                    if reason := self._blocked(row["channel_id"]):
                        raise AttemptRejected(reason)
                    if caption and (not pinned or not pinned(now)):
                        raise AttemptRejected("not_admitted")

                return check

            try:
                attempt = self.ledger.begin_attempt(
                    intent_id, prepare_commit=prepare if first else None
                )
            except AttemptRejected as exc:
                commit.close()
                reason = exc.args[0]
                self.ledger.fail_intent(intent_id, reason)
                return ("selection_revoked" if reason == "not_admitted" else "failed"), None
            if split and not started:
                # Publish on the storage owner after commit, before a later cancel
                # can observe the attempt or the event loop resumes the sender.
                group = row["trace_id"], split["group_id"]
                self.groups[group] = (self.clock.monotonic() + self.group_max, CancelToken())
        return None, attempt
