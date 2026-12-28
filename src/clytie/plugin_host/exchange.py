"""工具进程的私有控制帧和一次性交换。文件名由本次操作推导，不接受路径。"""

import asyncio
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .support import finish_cleanup

LIMIT = 64 * 1024
CAPACITY = 64 * 1024 * 1024


def encode(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False).encode()


def frame(identity, kind, value):
    data = encode([identity, kind, value]) + b"\n"
    if len(data) > LIMIT:
        raise ValueError("oversized frame")
    return data


class Exchange:
    def __init__(self, root=None):
        self.root = Path(root or tempfile.mkdtemp(prefix="tool-"))
        self.directory = self.root.lstat()
        self.jobs = set()
        self.closing = False
        self.peak_files = self.peak_bytes = 0

    async def run(self, func, *args):
        # 取消等待只交还控制权。回收者要等线程实际结束。
        if self.closing:
            raise ValueError("exchange closed")
        task = asyncio.create_task(asyncio.to_thread(func, *args))
        self.jobs.add(task)

        def finished(job):
            self.jobs.discard(job)
            if not job.cancelled():
                job.exception()

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def close(self):
        self.closing = True
        if self.jobs:
            await asyncio.gather(*self.jobs, return_exceptions=True)
        await asyncio.to_thread(self._clean)

    def _check_directory(self):
        current = self.root.lstat()
        if not stat.S_ISDIR(current.st_mode) or not os.path.samestat(current, self.directory):
            raise ValueError("exchange directory changed")

    def _clean(self):
        self._check_directory()
        for path in self.root.iterdir():
            if re.fullmatch(r"[0-9a-f]{32}-[0-9]{1,8}", path.name):
                path.unlink()
        self.root.rmdir()

    def _path(self, key, size):
        if type(size) is not int or not 0 <= size <= CAPACITY:
            raise ValueError("exchange size")
        self._check_directory()
        return self.root / f"{hashlib.sha256(encode(key)).hexdigest()[:32]}-{size}"

    def _usage(self):
        sizes = [int(p.name.split("-")[1]) for p in self.root.iterdir()]
        total = sum(sizes)
        if total > CAPACITY:
            raise ValueError("exchange full")
        self.peak_files = max(self.peak_files, len(sizes))
        self.peak_bytes = max(self.peak_bytes, total)

    def write(self, key, data):
        size = len(data)
        path = self._path(key, size)
        # 双方都先独占创建，以文件名预留准确字节数，再检查所有在途读写。
        # 最后创建者一定能看见尚未被消费的其他预留。
        # 独占创建失败时该路径属于别的写入，不能撤销它的预留。
        stream = path.open("xb")
        try:
            with stream:
                self._usage()
                if stream.write(data) != size:
                    raise OSError("short exchange write")
            return [path.name, size, hashlib.sha256(data).hexdigest()]
        except BaseException:
            self._check_directory()
            path.unlink()
            raise

    def _file(self, key, ref):
        name, size, _ = ref
        path = self._path(key, size)
        if name != path.name:
            raise ValueError("wrong transfer")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != size:
            raise ValueError("invalid exchange file")
        return path, before

    def read(self, key, ref):
        _, size, digest = ref
        path, before = self._file(key, ref)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise ValueError("exchange changed")
            self._usage()
            data = stream.read(size + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("exchange corrupted")
        path.unlink()
        return data

    def pack(self, identity, kind, value, index=0, control=None):
        # 头部和凭据只能放在 control。HTTP 响应正文保留原始字节。
        binary = isinstance(value, bytes)
        data = value if binary else encode(value)
        if len(data) <= LIMIT:
            inline = data.decode("latin1") if binary else value
            try:
                return frame(identity, kind, [index, control, "inline", inline])
            except ValueError:
                if value is None:
                    raise
        key = [identity, kind, index]
        name = self._path(key, len(data)).name
        # 文件引用也要能完整装进控制帧，先排除超长头部。
        frame(identity, kind, [index, control, "file", [name, len(data), "0" * 64]])
        ref = self.write(key, data)
        try:
            return frame(identity, kind, [index, control, "file", ref])
        except BaseException:
            self._discard(key, ref)
            raise

    def _discard(self, key, ref):
        path, _ = self._file(key, ref)
        path.unlink()

    async def discard(self, message):
        # 仅用于本端打包后确定未发送的帧。交给管道后由对端消费或退出后清理。
        identity, kind, (index, _, mode, ref) = json.loads(message)
        if mode == "file":
            _, cancelled = await finish_cleanup(
                self.run(self._discard, [identity, kind, index], ref)
            )
            if cancelled:
                raise asyncio.CancelledError

    async def prepare(self, *args):
        # 未发送时编号可以复用。待线程关掉句柄并撤销预留后才能释放发送锁。
        message, cancelled = await finish_cleanup(self.run(self.pack, *args))
        if cancelled:
            await self.discard(message)
            raise asyncio.CancelledError
        return message

    def unpack(self, identity, kind, envelope, binary=False):
        index, _, mode, value = envelope
        if mode == "inline":
            return value.encode("latin1") if binary else value
        if mode != "file":
            raise ValueError("invalid transfer")
        data = self.read([identity, kind, index], value)
        return data if binary else json.loads(data)
