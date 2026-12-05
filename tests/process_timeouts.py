"""Wall-clock guard for test-owned workers under parallel CI load."""

import sys

PROCESS_WAIT_TIMEOUT = 120 if sys.platform == "win32" else 30
