"""Private child entry point. Inherit the plugin's stdio and keep its process tree owned."""

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path


def adopt_orphans():
    """Linux reparents daemonized descendants to this guard, including new sessions."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, *([ctypes.c_ulong] * 4)]
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def reap_orphans():
    children = Path("/proc/thread-self/children")
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid:
            continue
        # At this point only the guard can reap these children, so their pids
        # cannot be reused between enumeration and signalling.
        for child in children.read_text().split():
            try:
                os.kill(int(child), signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.waitpid(-1, 0)


def main():
    # On Windows the host places this process in its kill-on-close Job before release.
    if os.read(0, 1) != b"\0":
        return 1
    if sys.platform == "win32":
        return subprocess.call(sys.argv[2:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)

    control = int(sys.argv[1])
    linux = sys.platform.startswith("linux")
    if linux:
        adopt_orphans()
    worker = subprocess.Popen(sys.argv[2:], start_new_session=True)

    def end_tree():
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def watch_host():
        # Only the host owns the writing end. EOF also covers abrupt companion death.
        try:
            os.read(control, 1)
        finally:
            if linux:
                worker.kill()
            else:
                end_tree()

    threading.Thread(target=watch_host, daemon=True).start()
    try:
        code = worker.wait()
    finally:
        if linux:
            reap_orphans()
        else:
            end_tree()
    if code < 0:
        signum = -code
        if signum not in {signal.SIGKILL, signal.SIGSTOP}:
            signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    return code


if __name__ == "__main__":
    sys.exit(main())
