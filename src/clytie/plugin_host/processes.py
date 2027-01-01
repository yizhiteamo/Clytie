"""Host-owned subprocess pipes, byte limits and process trees."""

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

from clytie.supervisor.processes import Job

from .support import finish_cleanup, timed

_SYSTEM_ENV = frozenset(
    "PATH PATHEXT SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE TEMP TMP TMPDIR HOME USERPROFILE LOCALAPPDATA APPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) LANG LC_ALL".split()
)


def process_env(inherit, env):
    if inherit:
        return {**os.environ, **(env or {})}
    clean = {}
    for key, value in os.environ.items():
        name = key.upper() if os.name == "nt" else key
        if name in _SYSTEM_ENV or (
            name.startswith("DOCKER_")
            and not any(x in name for x in ("AUTH", "PASSWORD", "TOKEN", "SECRET", "API_KEY"))
        ):
            clean[key] = value
    return {**clean, **(env or {})}


async def _discard(stream):
    total = 0
    while chunk := await stream.read(8192):
        total += len(chunk)
    return total


class _Protocol(asyncio.subprocess.SubprocessStreamProtocol):
    def __init__(self, limit, loop, withdrawn=None):
        super().__init__(limit, loop)
        self.exited = asyncio.Event()
        self.withdrawn = withdrawn

    def process_exited(self):
        # 已排队的领取不能等到管道 EOF 才知道原执行者退出。
        if self.withdrawn is not None:
            self.withdrawn.cancel("unavailable")
        self.exited.set()
        super().process_exited()


class ManagedProcess:
    @classmethod
    async def start_worker(cls, script, *, cwd, clock, limit, withdrawn):
        """Own the interpreter itself. This worker cannot launch business processes."""
        import sysconfig

        loop = asyncio.get_running_loop()
        protocol = _Protocol(limit, loop, withdrawn)
        job = Job()
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
        process = None
        try:
            transport, _ = await loop.subprocess_exec(
                lambda: protocol,
                getattr(sys, "_base_executable", None) or sys.executable,
                "-I",
                "-S",
                str(script),
                sysconfig.get_path("purelib"),
                sysconfig.get_path("platlib"),
                cwd=cwd,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            process = asyncio.subprocess.Process(transport, protocol, loop)
            job.assign(transport.get_extra_info("subprocess"))
            # The worker waits for the first host frame before importing any plugin.
            return cls(process, protocol.exited, job, None, limit, clock, None, _discard)
        except BaseException:
            job.close()
            if process is not None:
                process.stdin.close()
                await process.wait()
            raise

    async def reap_worker(self, *, graceful=False):
        """A broken pipe alone is not evidence that the worker has exited."""
        if graceful:
            self._process.stdin.close()
            try:
                await timed(self._exited.wait(), self._clock, 2)
            except TimeoutError:
                pass
        if self.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
        await self.stop(timeout_s=0)

    async def wait_exit(self):
        await self._exited.wait()

    async def worker_line(self):
        # The owner must be notified immediately on overrun, before it kills the
        # interpreter. The ordinary plugin process path owns a separate guard.
        async with self._read_lock:
            line = await self._process.stdout.readline()
            if len(line) > self._limit:
                raise ValueError("oversized frame")
            return line

    @classmethod
    async def start(
        cls, args, *, env, max_line_bytes, cwd, clock, log, inherit_env=True, stderr_reader=_discard
    ):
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
                env=process_env(inherit_env, env),
                **options,
            )
            process = asyncio.subprocess.Process(transport, protocol, loop)
            job.assign(transport.get_extra_info("subprocess"))
            process.stdin.write(b"\0")
            await process.stdin.drain()
            return cls(
                process,
                protocol.exited,
                job,
                control_write,
                max_line_bytes,
                clock,
                log,
                stderr_reader,
            )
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

    def __init__(self, process, exited, job, control, limit, clock, log, stderr_reader):
        self._process, self._exited = process, exited
        self._waited = None
        self._job, self._control = job, control
        self._limit, self._clock, self._log = limit, clock, log
        self._stderr = asyncio.create_task(stderr_reader(process.stderr))
        self._watch = asyncio.create_task(self._watch_exit())
        self._stop_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._drain_lock = asyncio.Lock()

    @property
    def returncode(self):
        return self._process.returncode

    @property
    def waited(self):
        return self.reaped(self._process)

    def reaped(self, child):
        """A pipe closing or process_exited alone does not prove wait() succeeded."""
        return (
            child is self._process
            and self._exited.is_set()
            and self.returncode is not None
            and self._waited is not None
            and self._waited[0] is child
            and self._waited[1] == self.returncode
        )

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
        size = await self._stderr
        if self._log is not None:
            self._log.info("subprocess.stderr_drained", byte_count=size)

    async def write(self, data):
        if not isinstance(data, bytes):
            raise TypeError("process input must be bytes")
        self._process.stdin.write(data)
        # Python 3.10 的管道只支持一个 drain 等待者。
        # 先整帧写入，避免取消通知排在其他回调的等待之后。
        async with self._drain_lock:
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
                child = self._process
                self._waited = child, await child.wait()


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


async def run_once(args, *, clock, cwd, env, inherit_env, input, timeout_s, max_output_bytes):
    """Use the same guarded launch and tree ownership as the long-lived handle."""
    from clytie.sdk.types import ProcessResult

    # The guard itself starts successfully even if its child cannot be launched.
    program = args[0]
    if os.path.dirname(program):
        program = str(Path(cwd or os.curdir) / program)
    if not shutil.which(program, path=process_env(inherit_env, env).get("PATH")):
        raise FileNotFoundError("subprocess executable unavailable")
    remaining = max_output_bytes
    truncated = False
    out, err = bytearray(), bytearray()

    async def collect(stream, dest):
        nonlocal remaining, truncated
        while chunk := await stream.read(65_536):
            take = min(remaining, len(chunk))
            dest.extend(chunk[:take])
            remaining -= take
            truncated |= take < len(chunk)
        return len(dest)

    async def execute():
        handle, cancelled = await finish_cleanup(
            ManagedProcess.start(
                args,
                env=env,
                inherit_env=inherit_env,
                max_line_bytes=65_536,
                cwd=cwd,
                clock=clock,
                log=None,
                stderr_reader=lambda stream: collect(stream, err),
            )
        )
        process = handle._process
        reader = asyncio.create_task(collect(process.stdout, out))

        async def finish():
            handle._end_tree()
            await handle._watch
            await reader
            await process.wait()

        try:
            if cancelled:
                raise asyncio.CancelledError
            try:
                if input:
                    await handle.write(input)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()
            await handle._exited.wait()
        finally:
            _, interrupted = await finish_cleanup(finish())
            if interrupted:
                raise asyncio.CancelledError
        return ProcessResult(
            returncode=handle.returncode, stdout=bytes(out), stderr=bytes(err), truncated=truncated
        )

    return await timed(execute(), clock, timeout_s, join_cancelled=True)
