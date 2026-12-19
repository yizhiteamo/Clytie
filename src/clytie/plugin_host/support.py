"""宿主内部的持久化、日志和注入时钟超时工具。"""

import asyncio
import json
import logging
import threading
from pathlib import Path

from clytie.diagnostics import log_safely
from clytie.sdk.immutable import thaw

from .snapshots import atomic_write, contained


class CaptionCommits:
    """One source instance or unpaused interval, shared with the storage owner."""

    def __init__(self):
        self.lock = threading.Lock()
        self.retired = threading.Event()

    async def retire(self):
        # Revoke queued captions immediately. Only a registration already
        # inside the commit can delay shutdown, never a platform call.
        self.retired.set()
        if self.lock.locked():
            await asyncio.to_thread(self._drain)

    def _drain(self):
        with self.lock:
            pass


def json_copy(value):
    return json.loads(json.dumps(thaw(value), ensure_ascii=False, allow_nan=False))


class HostLog:
    def __init__(self):
        self.entries = []
        self._logger = logging.getLogger("clytie.plugin_host")

    def _write(self, level, msg, fields):
        fields = json_copy(fields)
        self.entries.append((level, msg, fields))
        log_safely(getattr(self._logger, level), "%s %s", msg, fields)

    def debug(self, msg, **fields):
        self._write("debug", msg, fields)

    def info(self, msg, **fields):
        self._write("info", msg, fields)

    def warning(self, msg, **fields):
        self._write("warning", msg, fields)

    def error(self, msg, **fields):
        self._write("error", msg, fields)


def _consume(task):
    if not task.cancelled():
        task.exception()


async def finish_cleanup(operation):
    """即使调用方再次取消也先完成清理，调用方随后传播取消。"""
    task = asyncio.create_task(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    return task.result(), cancelled


async def timed(operation, clock, seconds, *, join_cancelled=False):
    task = asyncio.ensure_future(operation)
    timer = asyncio.create_task(clock.sleep(seconds))
    try:
        done, _ = await asyncio.wait((task, timer), return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return await task
        raise TimeoutError("plugin clock budget exceeded")
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(_consume)
            if join_cancelled:
                # A one-shot process must be reaped before the plugin removes its files.
                async def join():
                    await asyncio.gather(task, return_exceptions=True)

                await finish_cleanup(join())
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)


class FileStorage:
    def __init__(self, path, clock, *, staged=False):
        self.path, self.clock = Path(path), clock
        self.path.mkdir(parents=True, exist_ok=True)
        self._file = contained(self.path, self.path / ".values.json")
        self._lock = asyncio.Lock()
        self._staged = staged
        self._pending = None

    @staticmethod
    def _key(key):
        if not isinstance(key, str) or len(key) > 200:
            raise ValueError("storage key must be a string of at most 200 characters")

    def _load(self):
        if self._pending is not None:
            return self._pending
        if not self._file.exists():
            return {}
        value = json.loads(contained(self.path, self._file).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("invalid plugin key-value file")
        return value

    def _save(self, values):
        if self._staged:
            self._pending = values
        else:
            atomic_write(self._file, json.dumps(values, ensure_ascii=False).encode())

    def _commit_start(self):
        """Failed starts (including their stop hooks) never publish private writes."""
        if self._pending is not None:
            atomic_write(self._file, json.dumps(self._pending, ensure_ascii=False).encode())
            self._pending = None
        self._staged = False

    async def get(self, key):
        self._key(key)
        await self.clock.sleep(0)
        async with self._lock:
            return json_copy(self._load().get(key))

    async def set(self, key, value):
        self._key(key)
        value = json_copy(value)
        if len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) > 1024 * 1024:
            raise ValueError("storage value exceeds one MiB")
        await self.clock.sleep(0)
        async with self._lock:
            values = self._load()
            values[key] = value
            self._save(values)

    async def delete(self, key):
        self._key(key)
        await self.clock.sleep(0)
        async with self._lock:
            values = self._load()
            values.pop(key, None)
            self._save(values)

    async def keys(self, prefix=""):
        self._key(prefix)
        await self.clock.sleep(0)
        return sorted(key for key in self._load() if key.startswith(prefix))
