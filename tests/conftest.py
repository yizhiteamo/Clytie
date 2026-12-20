from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from xdist.scheduler import LoadGroupScheduling


@pytest.fixture
def short_tmp_path():
    """Keep nested backup and SQLite paths short even under an xdist worker."""
    with TemporaryDirectory(prefix="ct-") as directory:
        yield Path(directory)


class TimedStorageScheduling(LoadGroupScheduling):
    """Run the wall-clock storage group on the last remaining worker."""

    def _assign_work_unit(self, node):
        if "timed_storage" in self.workqueue:
            self.workqueue.move_to_end("timed_storage")
            if len(self.workqueue) == 1 and len(self.nodes) > 1:
                # Let other workers finish their queued tests. Keep one for the group.
                if any(other is not node and not other.shutting_down for other in self.nodes):
                    node.shutdown()
                return
        super()._assign_work_unit(node)

    def remove_node(self, node):
        crash_item = super().remove_node(node)
        if "timed_storage" in self.workqueue and len(self.nodes) == 1:
            self._reschedule(self.nodes[0])
        return crash_item


@pytest.hookimpl(tryfirst=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getoption("dist") == "loadgroup":
        return TimedStorageScheduling(config, log)


# Diagnostic draft only. Transport aggregate counters through xdist, never test data.
_reuse_rows = pytest.StashKey[dict]()


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    rows = getattr(node, "workeroutput", {}).get("reuse_metrics", {})
    counts = node.config.stash.setdefault(_reuse_rows, {})
    for module, metrics in rows.items():
        counts.setdefault(module, []).append(metrics)


def pytest_terminal_summary(terminalreporter):
    for module, rows in sorted(terminalreporter.config.stash.get(_reuse_rows, {}).items()):
        totals = {}
        for row in rows:
            for key, value in row.items():
                totals[key] = totals.get(key, 0) + value
        fields = " ".join(f"{key}={value}" for key, value in sorted(totals.items()))
        terminalreporter.write_line(f"W2REUSE {module} scopes={len(rows)} {fields}")
