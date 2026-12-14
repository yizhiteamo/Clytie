"""已声明部署文档与配置历史；历史值按自身 Schema 排除凭据。"""

import re
import stat
from functools import cache

import yaml

from clytie.config import _pointer, load_home, repository_root, thaw
from clytie.config.model_fields import _at, model_fields
from clytie.config.plugin_fields import fields_for_schema
from clytie.config.plugin_history import read_history
from clytie.config.self_config import adjustable_nodes
from clytie.plugin_host.manifests import read_manifest
from clytie.plugin_host.snapshots import canonical, contained, identifier

from .container import _name
from .credentials import document_exclusions, redact_document

_EXCLUDED_NAMES = {
    ".git",
    ".venv",
    "__pycache__",
    "secrets",
    "run",
    "backups",
    "exports",
    "private-denylist.txt",
}


def _identity(path):
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns


def _tree(home, directory, check):
    """在进入每一目录前拒绝链接；记下目录和文件身份以发现捕获中变化。"""
    from .source import SourceError

    contained(home, directory)
    if not directory.exists():
        return {}
    if not directory.is_dir():
        raise SourceError("deployment_object_unsupported")
    result, pending = {}, [directory]
    while pending:
        check()
        path = pending.pop()
        if path != directory and path.name.casefold() in _EXCLUDED_NAMES:
            continue
        path = contained(home, path)
        identity = _identity(path)
        result[path.relative_to(home).as_posix()] = identity
        if stat.S_ISDIR(identity[2]):
            pending.extend(sorted(path.iterdir(), reverse=True))
        elif not stat.S_ISREG(identity[2]):
            raise SourceError("deployment_object_unsupported")
    return result


def _checked_changes(home, root, cid, raw):
    """Copy whole records only when each saved value has a known public destination."""
    from .source import SourceError

    try:
        rows = read_history(raw)
    except (ValueError, TypeError):
        raise SourceError("opaque_configuration_history") from None

    @cache
    def manifest(pid):
        try:
            identifier(pid)
            paths = [base / "plugins" / pid / "plugin.json" for base in (home, root) if base]
            (path,) = [p for p in paths if p.is_file()]
            return read_manifest(contained(path.parent, path), repo_root=root).data
        except (ValueError, TypeError, OSError, KeyError):
            return {}

    @cache
    def legacy_fields(pid):
        schema = manifest(pid).get("config", {})
        fields = {
            _pointer(parts)
            for parts, reason, group in fields_for_schema(thaw(schema))
            if not group and not reason
        }
        return fields | {
            f"self_config.allow.{pid}.{pointer}"
            for pointer in adjustable_nodes(schema)
            if pointer in fields
        }

    @cache
    def settings():
        report = load_home(home, repo_root=root)
        return thaw(report.plugin_configs.get(cid, {}))

    from clytie.config.model_bindings import ROUTES, pointer
    from clytie.config.model_bindings import bindings as model_bindings

    bindings = {pointer(path): key for key, path in ROUTES.values()}
    bindings.update(
        {
            pointer(path): key
            for _, key, path in model_bindings(settings().get("config", {}))
            if ":" in key
        }
    )

    @cache
    def current_binding(prefix):
        selected = (
            _at(
                settings().get("config", {}),
                tuple(int(x) if x.isdecimal() else x for x in prefix[1:].split("/")),
            )
            or {}
        )
        return selected.get("plugin")

    @cache
    def public_fields(pid, prefix):
        schema = manifest(pid).get("config", {})
        effective = settings().get("plugins", {}).get(pid, {})
        if prefix in bindings:
            chat = current_binding("/model")
            if pid == (current_binding(prefix) or chat):
                effective = settings().get(bindings[prefix]) or (
                    settings().get("model") if pid == chat else effective
                )
        return {
            field["path"]
            for field in model_fields(
                thaw(schema), effective or {}, prefix=(*prefix[1:].split("/"), "config")
            )
            if field["editable"]
        }

    def contributes(pid, point):
        return pid is None or (
            isinstance(pid, str) and point in manifest(pid).get("contributes", {})
        )

    def public_edit(item, edit, selected, previous):
        path = edit["path"]
        values = (edit["before"], edit["after"])
        if item["target"] == "core" and path == "/video/daily_minutes":
            return all(type(value) is int and value >= 0 for value in values)
        if not all(value is None or isinstance(value, str) for value in values):
            return False
        if item["target"] == "plugin":
            pid = item["id"]
            return path in public_fields(pid, "/plugins/" + pid)
        if path in {"/replies/network_wait_private", "/replies/fallback_private"}:
            return values == (None, None)
        if path == "/replies/source":
            return all(value in {"custom", "generated"} for value in values)
        if path == "/video/fetcher":
            return all(contributes(value, "video_fetcher") for value in values)
        if path == "/video/reader":
            return all(contributes(value, "video_reader") for value in values)
        if path == "/audio/transcriber":
            return all(contributes(value, "transcriber") for value in values)
        for prefix in bindings:
            if prefix != "/model" and path in {prefix, prefix + "/plugin"}:
                expected = selected.get(prefix, current_binding(prefix))
                return edit["after"] == expected and all(
                    contributes(value, "model") for value in values
                )
            if path.startswith(prefix + "/config/"):
                chat = current_binding("/model")
                after = selected.get(prefix, current_binding(prefix)) or chat
                before = previous.get(prefix, after) or chat
                # A newly selected provider may expose a different set of public fields.
                if not after or path not in public_fields(after, prefix):
                    return False
                return values[0] is None or (
                    isinstance(before, str) and path in public_fields(before, prefix)
                )
        return False

    kept, selected = [], {}
    # Walk back from the current bindings so earlier edits use their own provider's schema.
    for row in reversed(rows):
        if "items" not in row:
            fields = legacy_fields(row["plugin_id"])
            if all(edit["path"] in fields for edit in row["changes"]):
                kept.append(canonical(row) + b"\n")
            continue
        previous = {}
        for item in row["items"]:
            if item["target"] == "core":
                for edit in item["changes"]:
                    prefix = edit["path"].removesuffix("/plugin")
                    if prefix in bindings and prefix != "/model":
                        previous[prefix] = edit["before"]
        if all(
            public_edit(item, edit, selected, previous)
            for item in row["items"]
            for edit in item["changes"]
        ):
            kept.append(canonical(row) + b"\n")
            selected.update(previous)
    return b"".join(reversed(kept))


def capture_deployment(home, work, companions, repo_root, check):
    """只读固定命名空间；失败材料留在包根之外，不能以空捕获宣称完整。"""
    from .source import SourceError, _copy, _put, _small

    roots = [(home / "docs", None), (home / "config-history", "instance")]
    roots.extend((home / "companions" / cid / "config-history", "companion") for cid in companions)
    snapshots, entries, names = [], [], {}
    # The declared standalone deployment rules are documents, not the private
    # commit-scanning denylist. Only this explicit instance-relative file.
    rules = contained(home, home / "AGENTS.local.md")
    rules_identity = None
    if rules.exists():
        rules_identity = _identity(rules)
        if not stat.S_ISREG(rules_identity[2]):
            raise SourceError("deployment_object_unsupported")
        _name("AGENTS.local.md", names)
        entries.append(_copy(home, rules, work, "AGENTS.local.md", check))
    for directory, kind in roots:
        snapshot = _tree(home, directory, check)
        snapshots.append((directory, snapshot))
        for name, identity in snapshot.items():
            check()
            if stat.S_ISDIR(identity[2]):
                continue
            _name(name, names)
            path = contained(home, home / name)
            if kind is None:
                entries.append(_copy(home, path, work, name, check))
                continue
            if kind == "companion" and path == directory / "changes.jsonl":
                content = _checked_changes(
                    home, repo_root or repository_root(), directory.parent.name, _small(path)
                )
                entries.append(_put(work, name, content))
                continue
            filename = "clytie.local.yaml" if kind == "instance" else "companion.yaml"
            if path.suffix not in {".yaml", ".yml"} and not re.fullmatch(
                re.escape(filename) + r"\.[0-9TZ]+-[a-f0-9]+", path.name
            ):
                raise SourceError("opaque_configuration_history")
            raw = _small(path)
            if _identity(contained(home, path)) != identity:
                raise SourceError("snapshot_inconsistent")
            document = yaml.safe_load(raw)
            exclusions = document_exclusions(
                home, name, document, repo_root=repo_root, document_kind=kind
            )
            redacted = redact_document(document, name, exclusions)
            entries.append(_put(work, name, yaml.safe_dump(redacted, allow_unicode=True).encode()))
    for directory, before in snapshots:
        if _tree(home, directory, check) != before:
            raise SourceError("snapshot_inconsistent")
    if (rules.exists() and _identity(contained(home, rules)) or None) != rules_identity:
        raise SourceError("snapshot_inconsistent")
    return entries
