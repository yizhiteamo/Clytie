"""Host-owned subprocess pipes, byte limits and process trees."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

from clytie.supervisor.processes import Job

from .support import finish_cleanup, timed


async def _discard(stream):
    total = 0
    while chunk := await stream.read(8192):
        total += len(chunk)
    return total


class _Protocol(asyncio.subprocess.SubprocessStreamProtocol):
    def __init__(self, limit, loop):
        super().__init__(limit, loop)
        self.exited = asyncio.Event()

    def process_exited(self):
        self.exited.set()
        super().process_exited()


class ManagedProcess:
    @classmethod
    async def start(cls, args, *, env, max_line_bytes, cwd, clock, log):
        loop = asyncio.get_running_loop()
        protocol = _Protocol(max_line_bytes, loop)
        job = Job()
        control_read = control_write = None
        process = None
        try:
            if sys.platform == "win32":
                options = {"creationflags": subprocess.CREATE_NO_WINDOW}
            else:
                control_read, control_write = os.pipe()
                options = {"pass_fds": (control_read,), "start_new_session": True}
            # Use the base interpreter directly: a Windows venv redirector can start
            # its interpreter before the redirector itself is assigned to the job.
            guard = str(Path(__file__).with_name("process_guard.py"))
            executable = getattr(sys, "_base_executable", None) or sys.executable
            transport, _ = await loop.subprocess_exec(
                lambda: protocol,
                executable,
                "-I",
                "-S",
                guard,
                str(control_read),
                *args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env={**os.environ, **(env or {})},
                **options,
            )
            process = asyncio.subprocess.Process(transport, protocol, loop)
            job.assign(transport.get_extra_info("subprocess"))
            process.stdin.write(b"\0")
            await process.stdin.drain()
            return cls(process, protocol.exited, job, control_write, max_line_bytes, clock, log)
        except BaseException:
            job.close()
            if control_write is not None:
                os.close(control_write)
            if process is not None:
                # Closing stdin releases a guard still waiting for its handshake.
                # A released guard owns its worker until the control pipe closes.
                process.stdin.close()
                await asyncio.gather(
                    _discard(process.stdout), _discard(process.stderr), process.wait()
                )
            raise
        finally:
            if control_read is not None:
                os.close(control_read)

    def __init__(self, process, exited, job, control, limit, clock, log):
        self._process, self._exited = process, exited
        self._job, self._control = job, control
        self._limit, self._clock, self._log = limit, clock, log
        self._stderr = asyncio.create_task(_discard(process.stderr))
        self._watch = asyncio.create_task(self._watch_exit())
        self._stop_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()

    @property
    def returncode(self):
        return self._process.returncode

    def _end_tree(self):
        self._job.close()
        if self._control is not None:
            os.close(self._control)
            self._control = None

    async def _watch_exit(self):
        # Process exit can precede pipe EOF when descendants inherited stdout/stderr.
        await self._exited.wait()
        self._process.stdin.close()
        self._end_tree()
        self._log.info("subprocess.stderr_drained", byte_count=await self._stderr)

    async def write(self, data):
        if not isinstance(data, bytes):
            raise TypeError("process input must be bytes")
        self._process.stdin.write(data)
        await self._process.stdin.drain()

    async def read_line(self, cancel):
        cancel.raise_if_cancelled()
        async with self._read_lock:
            read = asyncio.create_task(self._process.stdout.readline())
            cancelled = asyncio.create_task(cancel.wait())
            try:
                await asyncio.wait((read, cancelled), return_when=asyncio.FIRST_COMPLETED)
                cancel.raise_if_cancelled()
                line = await read
                if len(line) > self._limit:
                    raise ValueError("oversized subprocess line")
                return line or None
            except ValueError:
                # StreamReader reports limit overruns without returning the line.
                self._end_tree()
                await self._watch
                await _discard(self._process.stdout)
                raise ValueError("oversized subprocess line") from None
            finally:
                read.cancel()
                cancelled.cancel()
                await asyncio.gather(read, cancelled, return_exceptions=True)

    async def stop(self, timeout_s=5):
        if timeout_s < 0:
            raise ValueError("invalid subprocess timeout")
        _, cancelled = await finish_cleanup(self._stop(timeout_s))
        if cancelled:
            raise asyncio.CancelledError

    async def _stop(self, timeout_s):
        async with self._stop_lock:
            self._process.stdin.close()
            try:
                await timed(self._exited.wait(), self._clock, timeout_s)
            except TimeoutError:
                self._end_tree()
            finally:
                await self._watch
                # Worker is gone; release any backpressured stdout transport even
                # if the plugin stopped before consuming all its output.
                async with self._read_lock:
                    await _discard(self._process.stdout)
                await self._process.wait()


class ProcessPool:
    """A single pool covers all account units of one companion plugin."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._handles = set()
        self._closed = False

    async def start(self, factory, *args, **kwargs):
        async with self._lock:
            if self._closed:
                raise RuntimeError("plugin stopped")
            self._handles = {handle for handle in self._handles if handle.returncode is None}
            if len(self._handles) >= 2:
                raise RuntimeError("subprocess limit reached")
            handle, cancelled = await finish_cleanup(factory(*args, **kwargs))
            self._handles.add(handle)
            if cancelled or self._closed:
                await finish_cleanup(handle.stop(timeout_s=0))
                if cancelled:
                    raise asyncio.CancelledError
                raise RuntimeError("plugin stopped")
            return handle

    async def close(self):
        self._closed = True
        async with self._lock:
            results = await asyncio.gather(
                *(handle.stop(timeout_s=0) for handle in self._handles), return_exceptions=True
            )
            self._handles.clear()
            for result in results:
                if isinstance(result, BaseException):
                    raise result
