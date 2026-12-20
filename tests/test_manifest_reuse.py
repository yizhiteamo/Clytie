"""Exercise module-local reuse with handwritten manifests, without loading plugins."""

import json
from pathlib import Path

import pytest

from clytie import config
from clytie.plugin_host import manifests

from .manifest_reuse import reuse_manifests
from .test_host_discovery import make_manifest


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Test the checkout schema even if the local installation also bundles one.
    monkeypatch.setattr(config, "files", lambda package: tmp_path / "package")
    root = tmp_path / "repo"
    schema = root / "schemas/plugin.schema.json"
    schema.parent.mkdir(parents=True)
    schema.write_bytes(
        (Path(__file__).resolve().parents[1] / "schemas/plugin.schema.json").read_bytes()
    )
    make_manifest(root / "plugins", "plugin-a")
    return root


def test_reuses_only_frozen_repository_entries_and_restores_reader(repo, tmp_path):
    original = manifests.read_manifest
    installed = tmp_path / "home/plugins"
    make_manifest(installed, "plugin-b")

    def discover():
        return manifests.discover(repo / "plugins", installed, repo_root=repo)

    with reuse_manifests(repo):
        first = discover()
        second = discover()
        assert first["plugin-a"] is second["plugin-a"]
        assert first["plugin-b"] is not second["plugin-b"]
        with pytest.raises(TypeError):
            first["plugin-a"].data["config"]["type"] = "string"
        first.clear()
        assert set(second) == {"plugin-a", "plugin-b"}
        make_manifest(installed, "plugin-a")
        with pytest.raises(manifests.ManifestError, match="globally unique"):
            discover()
    assert manifests.read_manifest is original
    with reuse_manifests(repo):
        fresh = manifests.discover(repo / "plugins", repo_root=repo)
        assert fresh["plugin-a"] is not second["plugin-a"]


def test_changed_or_invalid_manifest_is_revalidated(repo):
    path = repo / "plugins/plugin-a/plugin.json"
    with reuse_manifests(repo):
        first = manifests.read_manifest(path, repo_root=repo)
        before = path.read_bytes()
        data = json.loads(before)
        data["version"] = "1.0.1"
        path.write_text(json.dumps(data), encoding="utf-8")
        assert len(path.read_bytes()) == len(before)
        updated = manifests.read_manifest(path, repo_root=repo)
        assert str(first.version) == "1.0.0" and str(updated.version) == "1.0.1"
        path.write_text("{}", encoding="utf-8")
        with pytest.raises(manifests.ManifestError):
            manifests.read_manifest(path, repo_root=repo)
        path.write_text(json.dumps(data), encoding="utf-8")
        restored = manifests.read_manifest(path, repo_root=repo)
        assert restored == updated and restored is not updated


def test_directory_spelling_is_checked_even_on_case_insensitive_filesystems(repo):
    path = repo / "plugins/plugin-a/plugin.json"
    alias = repo / "plugins/PLUGIN-A/plugin.json"
    with reuse_manifests(repo):
        manifests.read_manifest(path, repo_root=repo)
        with pytest.raises(manifests.ManifestError):
            manifests.read_manifest(alias, repo_root=repo)


def test_schema_and_sdk_changes_cannot_reuse_an_old_result(repo, monkeypatch):
    path = repo / "plugins/plugin-a/plugin.json"
    schema = repo / "schemas/plugin.schema.json"
    source = schema.read_bytes()
    with reuse_manifests(repo):
        manifests.read_manifest(path, repo_root=repo)
        schema.write_text('{"not": {}}', encoding="utf-8")
        with pytest.raises(manifests.ManifestError):
            manifests.read_manifest(path, repo_root=repo)
        schema.write_bytes(source)
        manifests.read_manifest(path, repo_root=repo)
        monkeypatch.setattr(manifests, "SDK_VERSION", "2.0.0")
        with pytest.raises(manifests.ManifestError, match="range accepting SDK"):
            manifests.read_manifest(path, repo_root=repo)


def test_bundled_schema_takes_precedence_over_cached_checkout(repo, tmp_path):
    path = repo / "plugins/plugin-a/plugin.json"
    original = manifests.read_manifest
    with reuse_manifests(repo):
        manifests.read_manifest(path, repo_root=repo)
        bundled = tmp_path / "package/schemas/plugin.schema.json"
        bundled.parent.mkdir(parents=True)
        bundled.write_text('{"not": {}}', encoding="utf-8")
        with pytest.raises(manifests.ManifestError):
            manifests.read_manifest(path, repo_root=repo)
    assert manifests.read_manifest is original
