"""Edit companion YAML in place and retain configuration history."""

import json
import re
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import uuid4

import yaml as pyyaml
from ruamel.yaml import YAML
from ruamel.yaml.nodes import MappingNode, ScalarNode, SequenceNode
from ruamel.yaml.tokens import AliasToken, AnchorToken

from clytie.config import _UniqueLoader, load_home, repository_root
from clytie.config.permissions import CONSENT_DESCRIPTIONS
from clytie.plugin_host.manifests import ManifestError, read_manifest
from clytie.plugin_host.snapshots import atomic_write, contained, identifier

from .auth import APIError


def _document(source):
    yaml = YAML(typ="rt")
    try:
        if any(isinstance(t, (AliasToken, AnchorToken)) for t in yaml.scan(source)):
            raise APIError("config_not_writable")
        tree = yaml.compose(source)
    except APIError:
        raise
    except Exception:
        raise APIError("config_not_writable") from None
    if not isinstance(tree, MappingNode):
        raise APIError("config_not_writable")

    return tree


def children(node):
    if getattr(node, "flow_style", False):
        raise APIError("config_not_writable")
    return mapping(node)


def mapping(node):
    if not isinstance(node, MappingNode):
        raise APIError("config_not_writable")
    values = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value in values or key.value == "<<":
            raise APIError("config_not_writable")
        values[key.value] = value
    return values


def patch_source(source, patch):
    document = _document(source)
    root = children(document)
    newline = "\r\n" if "\r\n" in source else "\n"
    edits = []
    missing = []
    plugins_node = root.get("plugins")
    plugins = mapping(plugins_node) if plugins_node is not None else {}
    if plugins and plugins_node.flow_style:
        raise APIError("config_not_writable")
    updates = patch.get("plugins", {})
    if not isinstance(updates, dict):
        raise APIError("config_not_writable")
    for pid, fields in updates.items():
        identifier(pid)
        if (
            not isinstance(fields, dict)
            or not fields
            or fields.keys() - {"enabled", "approved_permissions"}
        ):
            raise APIError("config_not_writable")
        if "enabled" in fields and not isinstance(fields["enabled"], bool):
            raise APIError("config_not_writable")
        # A toggle without a consent field preserves the saved record, including its absence.
        record = fields.get("approved_permissions")
        if record is not None and (
            not isinstance(record, (list, tuple))
            or any(not isinstance(p, str) or p not in CONSENT_DESCRIPTIONS for p in record)
            or len(set(record)) != len(record)
        ):
            raise APIError("config_not_writable")
        if pid not in plugins:
            if "enabled" not in fields:
                raise APIError("config_not_writable")
            entry = f"  {json.dumps(pid)}:{newline}    enabled: {json.dumps(fields['enabled'])}{newline}"
            if record is not None:
                entry += f"    approved_permissions: {json.dumps(record)}{newline}"
            missing.append(entry + f"    config: {{}}{newline}")
            continue
        binding = plugins[pid]
        nodes = children(binding)
        keys = {key.value: key for key, _ in binding.value}
        for field, value in fields.items():
            node = nodes.get(field)
            if node is None:
                if value is not None:
                    pos = binding.value[0][0].start_mark
                    start = source.rfind("\n", 0, pos.index) + 1
                    line = " " * pos.column + field + ": " + json.dumps(value) + newline
                    edits.append((start, start, line))
                continue
            if field == "enabled":
                if not isinstance(node, ScalarNode) or node.tag != "tag:yaml.org,2002:bool":
                    raise APIError("config_not_writable")
            elif not isinstance(node, SequenceNode):
                raise APIError("config_not_writable")
            start, end = node.start_mark.index, node.end_mark.index
            replacement = json.dumps(value)
            if isinstance(node, SequenceNode) and not node.flow_style:
                # The block's end mark includes the next sibling's indentation and comments.
                end = node.value[-1].end_mark.index
                if node.start_mark.column <= keys[field].start_mark.column:
                    replacement = " " + replacement
            if value is None:
                start = keys[field].start_mark.index
                replacement = ""
            edits.append((start, end, replacement))
    if missing:
        text = "".join(missing)
        if plugins_node is None:
            pos = document.end_mark.index
            text = "plugins:" + newline + text
        else:
            # New entries only for the conventional indentation; refuse rather than reformat.
            if plugins and plugins_node.value[0][0].start_mark.column != 2:
                raise APIError("config_not_writable")
            pos = plugins_node.end_mark.index
            if plugins_node.flow_style:
                # Open an empty {} into a block after its line, retaining any comment.
                start = plugins_node.start_mark.index
                if not re.fullmatch(r"\{[ \t]*\}", source[start:pos]):
                    raise APIError("config_not_writable")
                edits.append((start, pos, ""))
                line_end = source.find("\n", pos)
                pos = len(source) if line_end < 0 else line_end + 1
        if pos and source[pos - 1] != "\n":
            text = newline + text
        edits.append((pos, pos, text))
    for start, end, text in sorted(edits, reverse=True):
        source = source[:start] + text + source[end:]
    return source


def config_error_field(home, error):
    try:
        file = Path(error.file).resolve().relative_to(home.resolve()).as_posix()
    except ValueError:
        file = "plugin_schema"
    return {"file": file, "pointer": error.pointer, "code": error.code or "config_invalid"}


def proposal_source(source, pid, account, changes, *, exact=False, self_config=None):
    """Apply a plugin's values to exactly one existing binding."""
    root = children(_document(source))
    channels = root.get("channels")
    if channels is not None and not isinstance(channels, SequenceNode):
        raise APIError("config_not_writable")
    matches = []
    for entry in channels.value if channels else ():
        plugin = mapping(entry).get("plugin")
        if isinstance(plugin, ScalarNode) and plugin.value == pid:
            matches.append(entry)
    if account is None:
        if matches or "plugins" not in root:
            raise APIError("config_binding_mismatch", 409)
        binding = mapping(root["plugins"]).get(pid)
    else:
        if len(matches) != 1:
            raise APIError("config_binding_mismatch", 409)
        binding = matches[0]
        account_node = mapping(binding).get("account")
        if not isinstance(account_node, ScalarNode) or account_node.value != account:
            raise APIError("config_binding_mismatch", 409)
    if not isinstance(binding, MappingNode):
        raise APIError("config_binding_mismatch", 409)

    update, finish = _yaml_edits(source, exact=exact)
    expected = pyyaml.safe_load(source)
    plugins = expected.get("plugins", {})
    if not isinstance(plugins, dict) or not isinstance(plugins.get(pid, {}), dict):
        raise APIError("config_not_writable")
    target = (
        plugins[pid]
        if account is None
        else next(entry for entry in expected["channels"] if entry["plugin"] == pid)
    )
    if plugins.get(pid, {}).get("enabled") is False:
        raise APIError("config_binding_mismatch", 409)
    config = mapping(binding).get("config")
    if changes is not None:
        if config is None:
            update(binding, {"config": changes})
        else:
            update(config, changes, target["config"] if exact else None)
        if exact:
            target["config"] = changes
        else:
            target.setdefault("config", {}).update(changes)
    if self_config is not None:
        # Only the allow map is editable. Keep implicitly defaulted limits absent.
        self_config = {**expected.get("self_config", {}), "allow": self_config["allow"]}
        if "self_config" in root:
            update(root["self_config"], self_config, expected["self_config"])
        else:
            update(_document(source), {"self_config": self_config})
        expected["self_config"] = self_config
    return finish(expected)


def _yaml_edits(source, *, exact, array_items=False):
    newline = "\r\n" if "\r\n" in source else "\n"
    edits = []

    def encode(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)

    def replace(child, key, value):
        start, end = child.start_mark.index, child.end_mark.index
        replacement = encode(value)
        if isinstance(child, ScalarNode) and child.style in {"|", ">"}:
            # Keep the terminating newline and indentation before the following key.
            end = len(source[:end].rstrip("\r\n "))
        elif isinstance(child, (SequenceNode, MappingNode)) and not child.flow_style:
            # A block's end mark is the following sibling, beyond its trailing comments.
            end = max(
                token.end_mark.index
                for token in YAML(typ="rt").scan(source)
                if start <= token.start_mark.index < token.end_mark.index <= end
            )
            if child.start_mark.column <= key.start_mark.column:
                replacement = " " + replacement
        if exact and isinstance(child, (SequenceNode, MappingNode)) and "#" in source[start:end]:
            raise APIError("config_not_writable")
        edits.append((start, end, replacement))

    def remove(node, index):
        key, child = node.value[index]
        start, end = key.start_mark.index, child.end_mark.index
        if isinstance(child, (MappingNode, SequenceNode)) and not child.flow_style:
            end = len(source[:end].rstrip("\r\n "))
        if "#" in source[start:end] and not isinstance(child, ScalarNode):
            raise APIError("config_not_writable")
        if node.flow_style:
            if index + 1 < len(node.value):
                end = node.value[index + 1][0].start_mark.index
            elif index:
                start = node.value[index - 1][1].end_mark.index
            if "#" in source[start:end]:
                raise APIError("config_not_writable")
        else:
            line = source.rfind("\n", 0, start) + 1
            after = source.find("\n", end)
            if after != -1 and not source[end:after].strip():
                start, end = line, after + 1
        edits.append((start, end, ""))

    def update(node, values, previous=None):
        fields = mapping(node)
        key_nodes = {key.value: key for key, _ in node.value}
        added = []
        if previous is not None:
            removed = fields.keys() - values.keys()
            if removed and (not values or (node.flow_style and len(removed) > 1)):
                start = node.start_mark.index
                end = node.end_mark.index
                if not node.flow_style:
                    end = max(child.end_mark.index for _, child in node.value)
                    end = len(source[:end].rstrip("\r\n "))
                if "#" in source[start:end]:
                    raise APIError("config_not_writable")
                edits.append((start, end, encode(values)))
                return
            for index, (key, _) in enumerate(node.value):
                if key.value in removed:
                    remove(node, index)
        for key, value in values.items():
            child = fields.get(key)
            if child is None:
                added.append(f"{encode(key)}: {encode(value)}")
            elif previous is not None and encode(previous[key]) == encode(value):
                continue
            elif (
                isinstance(child, MappingNode)
                and isinstance(value, dict)
                and (previous is not None or mapping(child).keys() <= value.keys())
            ):
                update(child, value, previous[key] if previous is not None else None)
            elif (
                array_items
                and isinstance(child, SequenceNode)
                and isinstance(value, list)
                and len(child.value) == len(value)
            ):
                update_array(child, previous[key], value)
            else:
                replace(child, key_nodes[key], value)
        if not added:
            return
        if node.flow_style:
            pos = node.start_mark.index + 1
            edits.append((pos, pos, ", ".join(added) + (", " if fields else "")))
            return
        first_key = node.value[0][0].start_mark
        start = source.rfind("\n", 0, first_key.index) + 1
        if source[start : first_key.index].strip():
            # In a compact sequence mapping insert after the dash, before its first key.
            text = (newline + " " * first_key.column).join(added + [""])
            edits.append((first_key.index, first_key.index, text))
        else:
            text = "".join(" " * first_key.column + line + newline for line in added)
            edits.append((start, start, text))

    def update_array(node, old, values):
        if len(node.value) != len(values):
            raise APIError("config_not_writable")
        for item, previous, value in zip(node.value, old, values):
            if previous == value:
                continue
            if isinstance(item, MappingNode) and isinstance(value, dict):
                update(item, value, previous)
            elif isinstance(item, SequenceNode) and isinstance(value, list):
                update_array(item, previous, value)
            elif isinstance(item, ScalarNode) and isinstance(value, str):
                replace(item, item, value)
            else:
                raise APIError("config_not_writable")

    def finish(expected):
        nonlocal source
        for start, end, text in sorted(edits, reverse=True):
            source = source[:start] + text + source[end:]
        try:
            if json.dumps(pyyaml.safe_load(source), sort_keys=True) != json.dumps(
                expected, sort_keys=True
            ):
                raise APIError("config_not_writable")
        except pyyaml.YAMLError:
            raise APIError("config_not_writable") from None
        return source

    return update, finish


def model_document(source):
    root = _document(source)
    children(root)
    try:
        previous = pyyaml.load(source, Loader=_UniqueLoader)
        json.dumps(previous, allow_nan=False)
    except (ValueError, TypeError, RecursionError, pyyaml.YAMLError):
        raise APIError("config_not_writable") from None
    return root, previous


def model_source(source, root, previous, expected):
    """Update selected leaves without re-serializing their YAML siblings."""
    update, finish = _yaml_edits(source, exact=True, array_items=True)
    update(root, expected, previous)
    return finish(expected)


class ConfigWriter:
    def __init__(self, home, clock, *, validate=None):
        self.home, self.clock = Path(home), clock
        self._write_lock = Lock()
        self.validate = validate or (lambda: load_home(self.home).valid)

    @contextmanager
    def _commit(self):
        from clytie.backup.coordination import CaptureCoordinator, CaptureError

        path = contained(self.home, self.home / "supervisor/config-commit.lock")
        coordinator = CaptureCoordinator(path, self.clock)
        try:
            with coordinator.commit():
                yield
        except CaptureError:
            raise APIError("config_not_writable") from None

    def preview(self, cid, patch):
        identifier(cid)
        path = contained(self.home, self.home / "companions" / cid / "companion.yaml")
        try:
            candidate = patch_source(path.read_bytes().decode("utf-8"), patch)
        except APIError as exc:
            exc.result = {
                "patch": patch,
                "description": "配置不能安全写回，请手动修改列出的插件设置",
            }
            raise
        if any(
            fields.get("enabled") or fields.get("approved_permissions")
            for fields in patch.get("plugins", {}).values()
        ):
            report = load_home(self.home, _companion_source=(cid, candidate.encode("utf-8")))
            if not report.valid:
                raise APIError(
                    "config_invalid",
                    result={"errors": [config_error_field(self.home, e) for e in report.errors]},
                )
        return candidate

    def save(self, cid, patch, still_current=None):
        def prepare(source):
            if still_current is not None and not still_current():
                raise APIError("plan_stale", 409)
            return patch_source(source, patch)

        return self._save(cid, prepare)

    def save_proposal(self, cid, pid, account, changes):
        identifier(pid)

        def prepare(source):
            root = repository_root()
            bases = [self.home / "plugins"] + ([root / "plugins"] if root else [])
            paths = [
                base / pid / "plugin.json"
                for base in bases
                if (base / pid / "plugin.json").is_file()
            ]
            if len(paths) != 1:
                raise APIError("plugin_unavailable", 409)
            try:
                manifest = read_manifest(paths[0], repo_root=root)
            except ManifestError:
                raise APIError("plugin_unavailable", 409) from None
            if not changes or changes.keys() - set(manifest.data.get("config_writable", ())):
                raise APIError("config_not_writable")
            candidate = proposal_source(source, pid, account, changes)
            report = load_home(self.home, _companion_source=(cid, candidate.encode("utf-8")))
            if not report.valid or cid not in report.plugin_configs:
                raise APIError("config_invalid")
            return candidate

        return self._save(cid, prepare)

    def _save(self, cid, prepare):
        with self._write_lock:
            return self._save_locked(cid, prepare)

    def _save_locked(self, cid, prepare):
        identifier(cid)
        path = contained(self.home, self.home / "companions" / cid / "companion.yaml")
        before = path.read_bytes()
        after = prepare(before.decode("utf-8")).encode("utf-8")
        history = contained(self.home, path.parent / "config-history")
        history.mkdir(parents=True, exist_ok=True)
        suffix = self.clock.now().strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex
        backup = history / ("companion.yaml." + suffix)
        with self._commit():
            if path.read_bytes() != before:
                raise APIError("plan_stale", 409)
            atomic_write(backup, before)
            atomic_write(path, after)
        try:
            valid = self.validate()
        except Exception:
            valid = False
        if not valid:
            with self._commit():
                if path.read_bytes() == after:
                    atomic_write(path, before)
                    backup.unlink()
            raise APIError("config_invalid_after_write")
        files = sorted(
            p
            for p in history.iterdir()
            if re.fullmatch(r"companion\.yaml\.[0-9TZ]+-[a-f0-9]+", p.name)
        )
        for old in files[:-10]:
            contained(self.home, old)
            if old.is_symlink() or not old.is_file():
                raise APIError("config_not_writable")
            old.unlink()
        return {"saved": True}
