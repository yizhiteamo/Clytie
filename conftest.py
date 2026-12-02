"""CI deadlines cover fixture setup, test execution and fixture teardown."""

import faulthandler
import os
import sys

import pytest


class TestDeadline:
    def __init__(self, seconds, stderr):
        self.seconds = seconds
        self.stderr = stderr

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self):
        faulthandler.dump_traceback_later(self.seconds, file=self.stderr, exit=True)
        try:
            return (yield)
        finally:
            faulthandler.cancel_dump_traceback_later()


def pytest_configure(config):
    timeout = os.environ.get("CLYTIE_CI_TEST_TIMEOUT")
    if timeout is None:
        return
    # Pytest's own exception hook cancels the timer before a failing test's teardown.
    if config.pluginmanager.hasplugin("faulthandler"):
        raise pytest.UsageError("CLYTIE_CI_TEST_TIMEOUT requires -p no:faulthandler")
    seconds = int(timeout)
    # Keep the worker's original stderr even while pytest captures an individual test.
    stderr = os.fdopen(os.dup(sys.stderr.fileno()), "wb")
    faulthandler.enable(file=stderr)
    config.add_cleanup(stderr.close)
    config.add_cleanup(faulthandler.disable)
    config.pluginmanager.register(TestDeadline(seconds, stderr))
