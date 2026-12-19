"""Best-effort synchronous output for core diagnostics."""

import asyncio


def log_safely(method, message, /, *args, **fields):
    # No suspension point here. A CancelledError thrown by the log method
    # must not replace the operation's result or clear a pending task cancel.
    try:
        method(message, *args, **fields)
    except (Exception, asyncio.CancelledError):
        pass
