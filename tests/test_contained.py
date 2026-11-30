"""Offline checks for the shared private-state path boundary."""

import os
import stat
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from clytie.plugin_host.snapshots import SnapshotError, contained


@pytest.mark.parametrize("leaf_result", [r"\\?\C:\fictional\item", r"\\?\C:\$Extend\item"])
def test_contained_does_not_resolve_changing_leaf(tmp_path, monkeypatch, leaf_result):
    target = tmp_path / "item"
    target.touch()
    original = Path.resolve
    calls = []

    def resolve(path):
        if path == target:
            calls.append(path)
            return PureWindowsPath(leaf_result)
        return original(path)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert contained(tmp_path, target) == target
    assert not calls


@pytest.mark.parametrize(
    ("normal", "extended"),
    [
        (r"C:\fictional", r"\\?\C:\fictional"),
        (r"\\server\share\fictional", r"\\?\UNC\server\share\fictional"),
    ],
)
@pytest.mark.parametrize("prefixed_root", [True, False])
def test_contained_compares_root_and_parent_in_same_namespace(
    tmp_path, monkeypatch, normal, extended, prefixed_root
):
    parent = tmp_path / "state"
    parent.mkdir()
    target = parent / "item"
    root_result, parent_result = (extended, normal) if prefixed_root else (normal, extended)
    resolved = {
        tmp_path: PureWindowsPath(root_result),
        parent: PureWindowsPath(parent_result) / "state",
        target: PureWindowsPath(parent_result) / "state/item",
    }
    monkeypatch.setattr(Path, "resolve", lambda path: resolved[path])
    assert contained(tmp_path, target) == target


@pytest.mark.parametrize("leaf", ["", ".", "..", "C:item"])
def test_contained_rejects_invalid_final_component(tmp_path, leaf):
    parent = tmp_path / "state"
    parent.mkdir()
    with pytest.raises(SnapshotError):
        contained(tmp_path, str(parent) + os.sep + leaf)


def test_contained_rejects_paths_outside_root(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    for target in (root / ".." / "item", tmp_path / "item"):
        with pytest.raises(SnapshotError):
            contained(root, target)


def test_contained_rejects_links_to_an_outside_directory(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("creating symlinks requires a Windows privilege")
        raise
    for target in (link, link / "item"):
        with pytest.raises(SnapshotError):
            contained(root, target)


@pytest.mark.parametrize("component", ["root", "parent", "leaf"])
def test_contained_rejects_reparse_points_at_each_level(tmp_path, monkeypatch, component):
    parent = tmp_path / "state"
    parent.mkdir()
    target = parent / "item"
    target.touch()
    flagged = {"root": tmp_path, "parent": parent, "leaf": target}[component]
    original = Path.lstat

    def lstat(path):
        info = original(path)
        if path == flagged:
            return SimpleNamespace(
                st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(SnapshotError):
        contained(tmp_path, target)


@pytest.mark.parametrize("target", ["", ".", ".."])
def test_contained_rejects_missing_or_dot_leaf(tmp_path, monkeypatch, target):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SnapshotError):
        contained(tmp_path, target)


def test_contained_preserves_relative_path_for_new_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = Path("pending") / "item"
    assert contained(tmp_path, target) == target
    assert contained(tmp_path, tmp_path) == tmp_path


@pytest.mark.skipif(os.name != "nt", reason="Windows filename semantics")
@pytest.mark.parametrize("leaf", [".. ", "NUL", "C:relative"])
def test_contained_rejects_ambiguous_windows_leaf(tmp_path, monkeypatch, leaf):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SnapshotError):
        contained(tmp_path, leaf)


def test_contained_still_checks_parents_when_child_lstat_reports_enotdir(tmp_path, monkeypatch):
    parent = tmp_path / "file"
    parent.touch()
    target = parent / "child"
    original = Path.lstat
    inspected = []

    def lstat(path):
        inspected.append(path)
        if path == target:
            raise NotADirectoryError()
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert contained(tmp_path, target) == target
    assert parent in inspected
