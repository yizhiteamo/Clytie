"""Faults at a synchronous logger method or its standard logging handler."""

import asyncio
import logging

LOG_MODES = ("normal", "handler_error", "handler_cancel", "direct_error", "direct_cancel")


def inject_log(monkeypatch, log, mode, *events):
    """Keep an independent record of attempts even when output fails."""
    assert mode in LOG_MODES and events
    attempts = []

    def observe(msg, fields):
        if msg in events:
            attempts.append((msg, fields))
            if mode.endswith("_error"):
                raise RuntimeError("fictional log failure")
            if mode.endswith("_cancel"):
                raise asyncio.CancelledError("fictional log cancellation")

    def intercept(method):
        def write(msg, **fields):
            observe(msg, fields)
            method(msg, **fields)

        return write

    class Sink(logging.Handler):
        def emit(self, record):
            observe(*record.args)

    if mode.startswith("direct_"):
        for level in ("debug", "info", "warning", "error"):
            monkeypatch.setattr(log, level, intercept(getattr(log, level)))
    else:
        logger = logging.Logger("synthetic", logging.DEBUG)
        logger.addHandler(Sink())
        monkeypatch.setattr(log, "_logger", logger)
    return attempts
