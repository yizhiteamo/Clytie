"""Disposable web images. Only the host can turn a cache receipt into a read grant."""

import asyncio
import hashlib
import re
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

from clytie.plugin_host.snapshots import atomic_write, contained
from clytie.sdk.context import ServiceUnavailable
from clytie.sdk.types import AssetRef

from .store import _regular

# File names encode acquisition time, a unique receipt and a content check.
# The registry, content-addressed objects and backup index never see these IDs.
_NAME = re.compile("[0-9a-f]{64}")
_active = ContextVar("web_reply", default=None)
write_owner = ContextVar("web_cache_write_owner", default=None)


def encode(ref):
    return dict(cache=ref.asset_id, size=ref.size, media_type=ref.media_type)


def decode(row):
    return AssetRef(
        asset_id=row["cache"], size=row["size"], media_type=row["media_type"], origin="web_cache"
    )


class WebCache:
    def __init__(self, home, clock):
        self.home, self.clock = home, clock
        self.io = threading.Lock()
        self.lock = threading.Lock()
        self.pins = Counter()
        self.configure({})

    def configure(self, settings):
        self.maximum = settings.get("max_bytes", 2_000_000_000)
        self.days = settings.get("retention_days", 7)

    @property
    def root(self):
        return contained(self.home, self.home / "cache/web-images")

    @contextmanager
    def reply(self, finalization=None):
        held = set()
        binding = _active.set(held)
        try:
            yield held
        finally:
            _active.reset(binding)
            with self.lock:
                keys = tuple(held)
                held.clear()
                held.add(None)

            def release():
                for key in keys:
                    self.unpin(key)

            if finalization is not None and keys:
                finalization.on_complete(release)
            else:
                release()

    def unpin(self, key):
        with self.lock:
            self.pins[key] -= 1
            if not self.pins[key]:
                del self.pins[key]

    def reserve(self, refs):
        # Keep the availability check and the entire view request atomic with eviction.
        with self.io:
            return self._pin(*refs)

    def _pin(self, *refs):
        if not all(self.available(ref) for ref in refs):
            return False
        with self.lock:
            held = _active.get()
            if held is not None:
                if None in held:
                    return False
                for ref in refs:
                    if ref.asset_id not in held:
                        held.add(ref.asset_id)
                        self.pins[ref.asset_id] += 1
            return True

    def available(self, ref):
        key = ref.asset_id
        if not _NAME.fullmatch(key) or self.clock.now().timestamp() >= int(
            key[:16], 16
        ) / 1e6 + self.days * (24 * 3600):
            return False
        try:
            return _regular(contained(self.home, self.root / key)).st_size == ref.size
        except (OSError, ValueError):
            return False

    def read(self, ref):
        with self.io:
            if not self._pin(ref):
                raise KeyError(ref.asset_id)
            raw = (self.root / ref.asset_id).read_bytes()
            if len(raw) != ref.size or hashlib.sha256(raw).hexdigest()[:32] != ref.asset_id[32:]:
                raise ValueError("web_image_changed")
            return raw

    async def put(self, raw, mime, origin, *, source=None):
        writing = asyncio.to_thread(self._put, raw, mime, origin, source)
        owner = write_owner.get()
        if owner is None:
            return await writing
        # 强停插件只能取消等待。写线程退出并释放文件和锁后，才归还原调用的凭证。
        return await asyncio.shield(owner.track(asyncio.create_task(writing)))

    def _put(self, raw, mime, origin, source):
        with self.io:
            held = _active.get()
            if held is not None and None in held:
                raise asyncio.CancelledError
            if len(raw) > self.maximum:
                raise ServiceUnavailable("web_cache_full")
            root = self.root
            room = self.maximum - len(raw)
            idle = []
            with self.lock:
                active = set(self.pins)
            for path in root.glob("*"):
                if not _NAME.fullmatch(path.name):
                    continue
                stat = _regular(path)
                room -= stat.st_size
                if path.name not in active:
                    idle.append((path.name[:16], stat.st_mtime_ns, path, stat.st_size))
            for _, _, path, size in sorted(idle):
                if room >= 0:
                    break
                path.unlink()
                room += size
            if room < 0:
                raise ServiceUnavailable("web_cache_full")
            stamp = (
                source.asset_id[:16]
                if source
                else f"{int(self.clock.now().timestamp() * 1e6):016x}"
            )
            key = stamp + uuid4().hex[:16] + hashlib.sha256(raw).hexdigest()[:32]
            ref = AssetRef(asset_id=key, media_type=mime, size=len(raw), origin=origin)
            atomic_write(contained(self.home, root / key), raw)
            self._pin(ref)
            return ref


@dataclass
class Grant:
    ref: AssetRef
    read: Callable[[], Awaitable[bytes]]
    observed: Callable[[], None] | None = None


_access = ContextVar("web_image_grant", default=None)


@contextmanager
def access(cid, pid, grants, token):
    binding = _access.set((cid, pid, grants, token))
    try:
        yield
    finally:
        grants.clear()
        _access.reset(binding)


def granted(cid, pid, key):
    current = _access.get()
    if current and current[:2] == (cid, pid) and key in current[2]:
        current[3].raise_if_cancelled()
        return current[2][key]
    return None
