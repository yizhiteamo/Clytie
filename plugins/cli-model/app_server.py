"""Codex stdio transport. A single reader demultiplexes replies and thread events."""

import asyncio
import json
import re
import secrets

from clytie.sdk import CancelToken, PluginUnavailable
from clytie.sdk.types import ProcessResult

from .events import refusal
from .presets import codex
from .runner import CheckFailed, _inspect, docker_args, kill_container

COMPACT_LIMIT = 1_000_000
RESIDENT_OPTIONS = [
    *codex.OPTIONS,
    'sandbox_mode="read-only"',
    f"model_auto_compact_token_limit={COMPACT_LIMIT}",
    'sqlite_home="/tmp/db"',
    'log_dir="/tmp/log"',
]


def valid_path(path, *, required=False):
    if path is None or path == "":
        return not required
    prefix = codex.HOME + "/sessions/"
    return (
        isinstance(path, str)
        and path.startswith(prefix)
        and all(part not in ("", ".", "..") for part in path[len(prefix) :].split("/"))
    )


def arguments(name, profile, image):
    args = docker_args(name, None, profile["runner"])
    return [
        *args,
        image,
        profile["command"][0],
        "app-server",
        "--stdio",
        "--strict-config",
        *(arg for key in codex.DISABLED for arg in ("--disable", key)),
        "--enable",
        "skip_host_skill_discovery",
        *(arg for opt in RESIDENT_OPTIONS for arg in ("-c", opt)),
    ]


async def bounded(clock, coro, seconds):
    work = asyncio.ensure_future(coro)
    alarm = asyncio.create_task(clock.sleep(seconds))
    try:
        await asyncio.wait((work, alarm), return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            raise TimeoutError
        return work.result()
    finally:
        work.cancel()
        alarm.cancel()
        await asyncio.gather(work, alarm, return_exceptions=True)


def message(value):
    if isinstance(value, dict):
        return str(value.get("message") or "")
    return str(value or "")


class Turn:
    """Normalize v2 notifications to the existing preset's JSONL selector contract."""

    def __init__(self, stats, bait, *, selecting=False, previous=None):
        self.selecting = selecting
        self.stats = stats
        self.bait = bait
        self.events = []
        self.backend_failure = None
        self.usage = {}
        self.id = None
        self.previous = previous
        self.reported_id = None
        self.refused = False
        self.unconfirmed = []
        self.conflicting_start = False
        self.completed = False
        self.started = False
        self.done = asyncio.Event()
        self.failure = None

    def emit(self, kind, **fields):
        self.events.append(dict(type=kind, **fields))

    def check_id(self, tid):
        if not isinstance(tid, str) or not tid or tid == self.previous:
            raise ValueError
        if self.reported_id not in (None, tid):
            raise ValueError
        self.reported_id = tid

    def bind(self, tid):
        self.check_id(tid)
        self.id = tid
        self.flush_notifications()

    def flush_notifications(self):
        waiting, self.unconfirmed = self.unconfirmed, []
        for numbered, method, params in waiting:
            if not numbered or self.id:
                self.accept(method, params)

    def acknowledge(self, reply):
        """A received start reply can establish identity even when the write fails."""
        if "error" in reply:
            if self.selecting and refusal(reply["error"]):
                self.refused = True
            return True
        detail = reply["result"].get("turn")
        tid = detail.get("id") if isinstance(detail, dict) else None
        if tid is None:
            # Missing fields don't contradict an independently confirmed turn.
            return False
        try:
            self.bind(tid)
        except ValueError:
            self.conflicting_start = True
            return False
        return True

    def receive(self, method, params):
        # A thread has one active turn. Numbered early items also have to
        # agree with the start response, including on a reused thread.
        tid = params.get("turnId")
        if tid is not None:
            self.check_id(tid)
        if method in ("turn/started", "turn/completed"):
            self.bind(params["turn"]["id"])
        elif self.selecting and isinstance(params.get("turn"), dict) and "id" in params["turn"]:
            tid = params["turn"]["id"]
            self.check_id(tid)
        if self.selecting and not self.id and (tid is not None or self.unconfirmed):
            # Executing tools violates the service isolation contract on any
            # turn. This health signal does not need a business owner.
            if method in ("item/started", "item/updated", "item/completed"):
                kind = params["item"].get("type")
                if kind and not refusal({"type": kind}):
                    self.check_activity(kind)
            # A numbered notification does not establish the current turn.
            # Defer all of its effects, including warnings and error classification.
            self.unconfirmed.append((tid is not None, method, params))
            return
        self.accept(method, params)

    def accept(self, method, params):
        blocked = False
        if self.selecting and method in (
            "turn/completed",
            "error",
            "item/started",
            "item/updated",
            "item/completed",
        ):
            # Preserve a structured refusal before normalization drops the
            # error code. Never classify it by matching user or model text.
            blocked = refusal(params) or refusal(params.get("turn")) or refusal(params.get("item"))
            if blocked:
                self.refused = True
                self.emit("refusal")
                if method.startswith("item/"):
                    # A refusal item is benign. A blocked tool is still tool activity.
                    kind = (params.get("item") or {}).get("type")
                    if not kind or refusal({"type": kind}):
                        return
        if method == "thread/tokenUsage/updated":
            raw = params["tokenUsage"]["last"]
            self.usage = {
                snake: raw.get(camel)
                for snake, camel in [
                    ("input_tokens", "inputTokens"),
                    ("cached_input_tokens", "cachedInputTokens"),
                    ("cache_write_input_tokens", "cacheWriteInputTokens"),
                    ("output_tokens", "outputTokens"),
                ]
            }
        elif method in ("turn/started", "turn/completed"):
            turn = params["turn"]
            if method == "turn/started":
                self.started = True
                self.emit("turn.started")
            elif not (self.selecting and self.done.is_set()):
                self.completed = turn["status"] == "completed"
                if self.completed:
                    self.emit("turn.completed", usage=self.usage)
                else:
                    self.emit(
                        "turn.failed", error={"message": message(turn.get("error")) or "failed"}
                    )
                self.done.set()
        elif method in ("item/started", "item/updated", "item/completed"):
            item = params["item"]
            kind = item["type"]
            # The server echoes the user input; it is not generated activity.
            if kind == "userMessage":
                return
            if kind == "agentMessage":
                kind = "agent_message"
            self.check_activity(kind)
            if kind not in self.stats["item_types"]:
                self.stats["item_types"].append(kind)
            if (
                kind == "error"
                and self.bait
                and (self.started or item.get("message") not in codex.STARTUP_WARNINGS)
            ):
                raise CheckFailed("unexpected_error_item")
            # An error carrying this frame's refusal is not a second, independent fault.
            if blocked and kind == "error":
                item = {**item, "refusal": True}
            self.emit(method.replace("/", "."), item={**item, "type": kind})
        elif method == "error":
            self.emit("error", message=message(params.get("error")) or "failed")
        elif (
            method in ("warning", "configWarning")
            and params.get("message") in codex.STARTUP_WARNINGS
        ):
            self.emit("item.completed", item={"type": "error", "message": params["message"]})

    def check_activity(self, kind):
        if kind not in ("userMessage", "agentMessage", "agent_message", "reasoning", "error"):
            self.tool(kind)

    def tool(self, name):
        safe = name if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) else "unknown"
        self.stats["item_types"].append(safe)
        raise CheckFailed("tool_activity")

    def result(self):
        return ProcessResult(
            stdout=b"\n".join(json.dumps(e, ensure_ascii=False).encode() for e in self.events),
            returncode=0,
            stderr=b"",
            truncated=False,
        )


class Connection:
    def __init__(self, ctx, profile, image, on_failure):
        self.ctx = ctx
        self.name = "clytie-cli-" + secrets.token_hex(16)
        self.args = arguments(self.name, profile, image)
        self.on_failure = on_failure
        self.seq = 0
        self.pending = {}
        self.turns = {}
        self.threads = set()
        self.deleting = {}
        self.runner = profile["runner"]
        self.writer = asyncio.Lock()
        self.handle = self.reader = None
        self.dead = False

    async def start(self):
        launched = self.ctx.clock.now()
        self.handle = await self.ctx.subprocess.start(self.args)
        self.reader = asyncio.create_task(self.read())
        self.startup_ms = await _inspect(
            self.ctx, self.name, self.reader, None, self.runner, launched, sessions=True
        )
        await self.rpc(
            "initialize",
            clientInfo={"name": "cli_model", "version": "1.0"},
            capabilities={"experimentalApi": True},
        )
        await self.write({"method": "initialized"})
        settings = (await self.rpc("config/read", includeLayers=False)).get("config")
        if (
            not isinstance(settings, dict)
            or settings.get("model_auto_compact_token_limit") != COMPACT_LIMIT
            or settings.get("sqlite_home") != "/tmp/db"
            or settings.get("log_dir") != "/tmp/log"
            or settings.get("service_tier") not in (None, "default", "standard")
        ):
            raise CheckFailed("environment_mismatch")

    def fail(self, reason):
        if self.dead:
            return
        self.dead = True
        for event in self.deleting.values():
            event.set()
        for future in self.pending.values():
            if not future.done():
                future.set_result(None)
        for turn in self.turns.values():
            turn.failure = turn.failure or "unavailable"
            turn.done.set()
        self.on_failure(self, reason)

    async def close(self):
        self.fail("stopped")
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        try:
            if self.handle:
                await self.handle.stop(timeout_s=1)
        finally:
            if self.handle:
                await kill_container(self.ctx, self.name)

    async def write(self, obj, future=None, start=None, issued=None):
        async with self.writer:
            if self.dead:
                raise CheckFailed("unavailable")
            try:
                data = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
                # A queued request cannot own replies or notifications yet.
                if future is not None:
                    self.pending[obj["id"]] = future
                if start is not None:
                    self.turns[obj["params"]["threadId"]] = start
                if issued is not None:
                    issued.set()
                await self.handle.write(data)
            except (PluginUnavailable, RuntimeError, OSError, ValueError):
                self.fail("exit")
                raise CheckFailed("unavailable") from None

    async def rpc(self, method, *, start=None, issued=None, **params):
        self.seq += 1
        key = self.seq
        future = asyncio.get_running_loop().create_future()
        accepted = False
        try:
            await self.write(
                {"id": key, "method": method, **({"params": params} if params else {})},
                future,
                start,
                issued,
            )
            reply = await future
            if reply is None:
                raise CheckFailed("unavailable")
        finally:
            self.pending.pop(key, None)
            # Only a request registered under the writer lock can have a reply.
            # Capture it once, without replacing a write error or cancellation.
            if start and future.done() and not future.cancelled():
                frame = future.result()
                accepted = frame is not None and start.acknowledge(frame)
        if start and not accepted:
            self.fail("protocol_error")
            raise CheckFailed("unavailable")
        if "error" in reply:
            raise Rejection(message(reply["error"]))
        return reply["result"]

    async def read(self):
        cancel = CancelToken()
        try:
            while line := await self.handle.read_line(cancel):
                if self.dead:
                    return
                self.dispatch(json.loads(line))
            self.fail("exit")
        except CheckFailed as exc:
            self.fail(str(exc))
        except (PluginUnavailable, RuntimeError, OSError):
            self.fail("exit")
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            self.fail("protocol_error")

    async def release(self, key):
        # The notification can precede the RPC result. A successful RPC alone
        # is not proof of deletion.
        event = self.deleting[key] = asyncio.Event()
        try:
            await self.rpc("thread/delete", threadId=key)
            await event.wait()
            if self.dead:
                raise CheckFailed("unavailable")
            self.threads.discard(key)
        finally:
            self.deleting.pop(key, None)

    async def loaded(self):
        cursor = None
        seen = set()
        loaded = set()
        while True:
            page = await self.rpc("thread/loaded/list", cursor=cursor)
            ids = page["data"]
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ValueError
            loaded.update(ids)
            cursor = page.get("nextCursor")
            if cursor is None:
                return loaded
            if not isinstance(cursor, str) or cursor in seen:
                raise ValueError
            seen.add(cursor)

    def dispatch(self, event):
        # Deliver a correlated refusal even if this same frame invalidates
        # the service. No waiting caller can resume before the health check.
        self.deliver(event)
        if "error" in event or event.get("method") in ("error", "turn/completed"):
            error = (
                event.get("error")
                or (event.get("params") or {}).get("error")
                or ((event.get("params") or {}).get("turn") or {}).get("error")
            )
            if error and re.search(
                r"no space left on device|\bENOSPC\b|os error 28\b", message(error), re.I
            ):
                raise ValueError

    def deliver(self, event):
        if "method" not in event:
            if not isinstance(event.get("result"), dict) and not isinstance(
                event.get("error"), dict
            ):
                raise ValueError
            key = event["id"]
            if type(key) is not int or not 1 <= key <= self.seq:
                raise ValueError
            if (future := self.pending.get(key)) and not future.done():
                future.set_result(event)
            return
        method = event["method"]
        params = event.get("params") or {}
        if "thread" in params and not valid_path(params["thread"].get("path")):
            raise ValueError
        if method == "thread/deleted":
            key = params["threadId"]
            if key in self.deleting:
                self.deleting[key].set()
            elif key in self.threads:
                raise ValueError
            return
        turn = self.turns.get(params.get("threadId"))
        try:
            if "id" in event or method.startswith(
                (
                    "item/command",
                    "item/fileChange",
                    "item/mcp",
                    "item/plan",
                    "item/autoApproval",
                    "turn/plan",
                    "turn/diff",
                    "tool/",
                )
            ):
                if turn:
                    turn.tool(method.split("/")[-1])
                raise CheckFailed("tool_activity")
            if method == "thread/compacted":
                raise ValueError
            if turn:
                turn.receive(method, params)
            elif method.startswith(("item/", "turn/")):
                raise ValueError
        except CheckFailed as exc:
            if turn:
                turn.failure = str(exc)
            raise


class Rejection(Exception):
    """RPC error text stays in memory for matching, never in logs."""
