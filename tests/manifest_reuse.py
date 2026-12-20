"""Opt-in reuse of validated checkout manifests within one pytest module."""

from collections import Counter
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from time import perf_counter_ns

import pytest

from clytie import config
from clytie.plugin_host import host, manifests


def _observe(stats, name, operation):
    @wraps(operation)
    def measured(*args, **kwargs):
        start = perf_counter_ns()
        try:
            return operation(*args, **kwargs)
        finally:
            elapsed = perf_counter_ns() - start
            stats[name] += 1
            stats[name + "_ns"] += elapsed

    return measured


@contextmanager
def reuse_manifests(root):
    stats = Counter()
    original = _observe(stats, "parse", manifests.read_manifest)
    outside = _observe(stats, "outside", manifests.read_manifest)
    bundled = config.files("clytie").joinpath("schemas", "plugin.schema.json")
    schema = root / "schemas/plugin.schema.json"
    cache = {}

    def inputs(path):
        start = perf_counter_ns()
        # Only the checkout has a known set of inputs. Let the real reader handle
        # packaged schemas, links and I/O errors, including its usual diagnostics.
        try:
            if bundled.is_file():
                stats["bundled"] += 1
                return None
            if path.is_symlink() or schema.is_symlink() or path.parent.is_symlink():
                stats["link"] += 1
                return None
            ready = perf_counter_ns()
            data = path.read_bytes()
            middle = perf_counter_ns()
            definition = schema.read_bytes()
            end = perf_counter_ns()
            stats["checks_ns"] += ready - start
            stats["manifest_ns"] += middle - ready
            stats["schema_ns"] += end - middle
            stats["pairs"] += 1
            return data, definition, manifests.SDK_VERSION
        except OSError:
            stats["io"] += 1
            return None

    def read(path, *, repo_root=None):
        if (
            repo_root != root
            or path.parent.parent != root / "plugins"
            or path.name != "plugin.json"
        ):
            if repo_root != root:
                stats["root_mismatch"] += 1
            return outside(path, repo_root=repo_root)
        start = perf_counter_ns()
        # Windows Path equality ignores case, but plugin IDs must match the directory exactly.
        name = str(path)
        key = inputs(path)
        cached = cache.get(name)
        if key is not None and cached is not None and cached[0] == key:
            stats["hit_ns"] += perf_counter_ns() - start
            stats["hit"] += 1
            return cached[1]
        if key is not None:
            stats["cold" if cached is None else "changed"] += 1
        else:
            stats["fallback"] += 1
        cache.pop(name, None)
        result = original(path, repo_root=repo_root)
        if key is not None and key == inputs(path):
            cache[name] = (key, result)
        return result

    # Discovery still builds a fresh mapping and checks for duplicate IDs.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(manifests, "read_manifest", read)
        yield stats


def _paired_reads(root):
    # Compare both readers on the same checkout and worker. Keep the calibration
    # separate from the counters collected during the tests.
    paths = sorted((root / "plugins").glob("*/plugin.json"))
    direct = manifests.read_manifest
    sample = Counter()

    def batch(reader):
        for path in paths:
            reader(path, repo_root=root)

    with reuse_manifests(root) as probe:
        cached = manifests.read_manifest
        batch(cached)
        initial_hits = probe["hit"]
        for reader in (direct, cached, cached, direct):
            start = perf_counter_ns()
            batch(reader)
            elapsed = perf_counter_ns() - start
            sample["direct_ns" if reader is direct else "reused_ns"] += elapsed
        sample["sample_n"] = 2 * len(paths)
        sample["sample_hits"] = probe["hit"] - initial_hits
    return sample


@pytest.fixture(scope="module")
def reuse_repository_manifests(request):
    # This draft only measures the existing opt-in modules. Timers are inclusive.
    root = Path(__file__).resolve().parents[1]
    with reuse_manifests(root) as stats:
        with pytest.MonkeyPatch.context() as patch:
            for obj, attr, name in (
                (host, "discover", "discover"),
                (host.PluginHost, "__init__", "init"),
                (host.PluginHost, "refresh", "refresh"),
            ):
                patch.setattr(obj, attr, _observe(stats, name, getattr(obj, attr)))
            yield
    if hasattr(request.config, "workeroutput"):
        rows = request.config.workeroutput.setdefault("reuse_metrics", {})
        module = request.module.__name__.split(".")[-1]
        if module == "test_catch_up":
            stats.update(_paired_reads(root))
        rows[module] = dict(stats)
