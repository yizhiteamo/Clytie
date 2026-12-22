"""Opt-in reuse of validated checkout manifests within one pytest module."""

from contextlib import contextmanager
from pathlib import Path

import pytest

from clytie import config
from clytie.plugin_host import manifests


@contextmanager
def reuse_manifests(root):
    original = manifests.read_manifest
    bundled = config.files("clytie").joinpath("schemas", "plugin.schema.json")
    schema = root / "schemas/plugin.schema.json"
    cache = {}

    def inputs(path):
        # Only the checkout has a known set of inputs. Let the real reader handle
        # packaged schemas, links and I/O errors, including its usual diagnostics.
        try:
            if (
                bundled.is_file()
                or path.is_symlink()
                or schema.is_symlink()
                or path.parent.is_symlink()
            ):
                return None
            return path.read_bytes(), schema.read_bytes(), manifests.SDK_VERSION
        except OSError:
            return None

    def read(path, *, repo_root=None):
        if (
            repo_root != root
            or path.parent.parent != root / "plugins"
            or path.name != "plugin.json"
        ):
            return original(path, repo_root=repo_root)
        # Windows Path equality ignores case, but plugin IDs must match the directory exactly.
        name = str(path)
        key = inputs(path)
        cached = cache.get(name)
        if key is not None and cached is not None and cached[0] == key:
            return cached[1]
        cache.pop(name, None)
        result = original(path, repo_root=repo_root)
        if key is not None and key == inputs(path):
            cache[name] = (key, result)
        return result

    # Discovery still builds a fresh mapping and checks for duplicate IDs.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(manifests, "read_manifest", read)
        yield


@pytest.fixture(scope="module")
def reuse_repository_manifests():
    with reuse_manifests(Path(__file__).resolve().parents[1]):
        yield
