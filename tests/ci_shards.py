"""Opt-in Windows CI sharding. Each xdist worker sees the full checkout."""

import hashlib
import json
import os
from collections import defaultdict

import pytest

# The first runner also handles the checks, smoke tests and distribution build.
FIRST_SHARD_RESERVE = 450


def allocate(rows):
    """Keep whole files and every connected set of load groups on one runner."""
    files = defaultdict(list)
    groups = {}
    parents = {}
    seen = set()

    def root(path):
        while path != parents[path]:
            path = parents[path]
        return path

    for key, marks in rows:
        if key in seen:
            raise pytest.UsageError(f"duplicate test ID: {key}")
        seen.add(key)
        path = key.split("::", 1)[0]
        files[path].append(key)
        parents.setdefault(path, path)
        for name in marks:
            other = groups.setdefault(name, path)
            parents[root(other)] = root(path)

    blocks = defaultdict(list)
    for path, keys in files.items():
        blocks[root(path)].extend(keys)
    parts = [[], [], []]
    loads = [min(FIRST_SHARD_RESERVE, len(seen) // 4), 0, 0]
    for block in sorted(blocks.values(), key=lambda keys: (-len(keys), min(keys))):
        index = loads.index(min(loads))
        parts[index].extend(block)
        loads[index] += len(block)
    if not all(parts):
        raise pytest.UsageError("empty CI shard")
    return [sorted(part) for part in parts]


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def verified_plan(receipts, executed):
    if not receipts or not receipts[0] or any(row != receipts[0] for row in receipts):
        return None
    plan, selection = receipts[0]
    return plan if selection == digest(sorted(executed)) else None


def pytest_addoption(parser):
    parser.addoption("--ci-shard", type=int, choices=(1, 2, 3), required=True)


def pytest_configure(config):
    shard = config.getoption("--ci-shard")
    if hasattr(config, "workerinput"):
        config.pluginmanager.register(SelectShard(shard))
    else:
        config.pluginmanager.register(CheckShard(shard))


class SelectShard:
    def __init__(self, shard):
        self.shard = shard

    # Include the loadgroup suffix added by xdist in the IDs checked by the controller.
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        def groups(item):
            for mark in item.iter_markers("xdist_group"):
                yield str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))

        plan = allocate((item.nodeid, groups(item)) for item in items)
        selection = plan[self.shard - 1]
        config.workeroutput["ci_receipt"] = (digest(plan), digest(selection))
        keep = set(selection)
        config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in keep])
        items[:] = [item for item in items if item.nodeid in keep]


class CheckShard:
    def __init__(self, shard):
        self.shard = shard
        self.receipts = []
        self.executed = []

    def pytest_testnodedown(self, node, error):
        self.receipts.append(None if error else node.workeroutput.get("ci_receipt"))

    def pytest_runtest_logreport(self, report):
        # Setup is reported even for a skipped test.
        if report.when == "setup":
            self.executed.append(report.nodeid)

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus != pytest.ExitCode.OK:
            return
        plan = verified_plan(self.receipts, self.executed)
        terminal = session.config.pluginmanager.getplugin("terminalreporter")
        if not plan:
            terminal.write_line("CI shard coverage or worker agreement failed", red=True)
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            return
        terminal.write_line(f"CI shard {self.shard}: {len(self.executed)} tests, plan {plan}")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as stream:
                print(f"plan_{self.shard}={plan}", file=stream)
