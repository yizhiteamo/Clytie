"""Plans for owner-editable model bindings and private reply notices."""

import asyncio
import hashlib
from copy import deepcopy
from dataclasses import dataclass

from clytie.agent.reply_notices import DEFAULT_TEXT
from clytie.config import _default_config, _pointer, load_home, thaw
from clytie.config.model_fields import model_fields
from clytie.plugin_host.snapshots import atomic_read, canonical, contained, identifier

from .appearance import estimate_check
from .auth import APIError
from .config_write import config_error_field, model_document, model_source
from .model_page import models_view
from .plugin_config import _history, append_history, reload_saved
from .plugin_details import configured, installed

MODEL_WARNING = "换模型会影响回复的质量、速度和费用。"
SELECTIONS = {
    "/attention/judge/model": "attention_model",
    "/memory/recollect/model": "recollect_model",
}
VIDEO_FETCHER = "/video/fetcher"
VIDEO_READER = "/video/reader"
DAILY_MINUTES = "/video/daily_minutes"
TRANSCRIBER = "/audio/transcriber"
REPLY_DEFAULTS = {
    "/replies/source": "custom",
    **{f"/replies/{kind}_private": text for kind, text in DEFAULT_TEXT.items()},
}
RESET = object()


def _invalid(cid, path, code="config_invalid"):
    return APIError(
        "config_invalid",
        result={
            "errors": [{"file": f"companions/{cid}/companion.yaml", "pointer": path, "code": code}]
        },
    )


def _parts(pointer):
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:])


def _get(node, parts, default=None):
    for key in parts:
        if isinstance(node, list) and key.isdecimal() and int(key) < len(node):
            node = node[int(key)]
        elif isinstance(node, dict) and key in node:
            node = node[key]
        else:
            return default
    return node


def _set(config, path, value, arrays):
    parts = _parts(path)
    parent = config
    for index, key in enumerate(parts[:-1]):
        if isinstance(parent, list):
            parent = parent[int(key)]
        elif key not in parent or parent[key] is None:
            if value is RESET:
                return
            parent[key] = deepcopy(arrays.get(parts[: index + 1], {}))
            parent = parent[key]
        else:
            parent = parent[key]
    if isinstance(parent, list):
        parent[int(parts[-1])] = value
    elif value is RESET:
        parent.pop(parts[-1], None)
    else:
        parent[parts[-1]] = value


def _changes(data):
    changes, reset = data.get("changes", {}), data.get("reset", [])
    if (
        data.keys() - {"changes", "reset"}
        or not isinstance(changes, dict)
        or not isinstance(reset, list)
        or not (changes or reset)
        or not all(isinstance(path, str) for path in [*changes, *reset])
        or len(set(reset)) != len(reset)
        or changes.keys() & set(reset)
    ):
        raise APIError("invalid_request")
    return {**changes, **dict.fromkeys(reset, RESET)}


def _binding_edits(changes):
    """An entire binding can only contain the same paths as individual edits."""
    edits = {}
    for path, value in changes.items():
        if path not in SELECTIONS or not isinstance(value, dict):
            edits[path] = value
            continue
        if (
            value.keys() - {"plugin", "config"}
            or "plugin" not in value
            or not isinstance(value.get("config", {}), dict)
        ):
            raise APIError("config_not_editable")
        expanded = {path + "/plugin": value["plugin"]}

        def leaves(prefix, node):
            for key, child in node.items():
                pointer = prefix + _pointer((key,))
                if isinstance(child, dict) and child:
                    leaves(pointer, child)
                else:
                    expanded[pointer] = child

        leaves(path + "/config", value.get("config", {}))
        if expanded.keys() & changes.keys():
            raise APIError("invalid_request")
        edits.update(expanded)
    return edits


def _simple(value, source):
    return {"value": value, "source": source, "editable": True}


def _index(page, config):
    fields = {}
    for row in [*page["rows"], *page["transcribers"], *page["video_readers"]]:
        for field in row.get("fields", []):
            fields[field["path"]] = field
    for selector in SELECTIONS:
        raw = _get(config, _parts(selector), RESET)
        pid = raw.get("plugin") if isinstance(raw, dict) else None
        fields[selector] = _simple(pid, "default" if raw is RESET else "companion")
        fields[selector + "/plugin"] = _simple(pid, "companion" if pid else "default")
    for path, default in ((VIDEO_READER, None), (VIDEO_FETCHER, None), (DAILY_MINUTES, 120)):
        value = _get(config, _parts(path), RESET)
        fields[path] = _simple(
            default if value is RESET else value, "default" if value is RESET else "companion"
        )
    raw = _get(config, _parts(TRANSCRIBER), RESET)
    fields[TRANSCRIBER] = _simple(
        None if raw is RESET else raw, "default" if raw is RESET else "companion"
    )
    return fields


def _reply_fields(config):
    if not isinstance(config.get("replies", {}), dict):
        raise APIError("config_invalid")
    result = {}
    for path, default in REPLY_DEFAULTS.items():
        value = _get(config, _parts(path), RESET)
        if value is not RESET and not isinstance(value, str):
            raise APIError("config_invalid")
        result[path] = _simple(
            default if value is RESET else value, "default" if value is RESET else "companion"
        )
    return result


def _lower_arrays(prefix, page, raw, manifests, report):
    group = _parts(prefix)
    pid = (
        group[1]
        if group[0] == "plugins"
        else (_get(raw, group + ("plugin",)) or page["chat_plugin"])
    )
    manifest = manifests[pid]
    defaults, _ = _default_config(thaw(manifest.data["config"]), manifest.path)
    layers = [defaults, thaw(report.instance.get("plugins", {}).get(pid, {}).get("config", {}))]
    if group[0] != "plugins":
        layers.append(_get(raw, ("plugins", pid, "config"), {}))
        if prefix != "/model" and pid == page["chat_plugin"]:
            layers.append(_get(raw, ("model", "config"), {}))
    return list(reversed(layers))


def _inherited(layers, parts):
    for layer in layers:
        value = _get(layer, parts, RESET)
        if value is not RESET:
            return value
    return RESET


def _model_edits(cid, page, raw, edits, manifests, report):
    settings = report.plugin_configs[cid]
    original = _index(page, raw)
    allowed = original.copy()
    effective = {"model": settings["model"]}
    for row in page["rows"]:
        if row["kind"] in ("attention", "recollect"):
            effective[row["path"].lstrip("/")] = (
                settings[SELECTIONS[row["path"]]] or settings["model"]
            )
    for pid, values in settings["plugins"].items():
        effective["plugins/" + pid] = values
    for root in SELECTIONS:
        change = root + "/plugin"
        nested = any(path.startswith(root + "/") for path in edits)
        if root in edits:
            if (_get(raw, _parts(root), {}) or {}).get("fallbacks"):
                raise _invalid(cid, root, "fallbacks_readonly")
            if nested or (edits[root] is not None and edits[root] is not RESET):
                raise APIError("config_not_editable")
            continue
        if not nested or all(
            value is RESET for path, value in edits.items() if path.startswith(root + "/")
        ):
            continue
        selected = original[change]["value"]
        pid = edits.get(change, selected or page["chat_plugin"])
        if not isinstance(pid, str) or pid not in manifests:
            raise _invalid(cid, change)
        manifest = manifests[pid].data
        if not configured(settings["config"], pid) or not manifest["contributes"].get("model"):
            raise _invalid(cid, change)
        if pid != selected:
            # A new binding never carries private configuration across providers.
            edits.setdefault(change, pid)
            prior = _get(raw, _parts(root), {}) or {}
            keep = {"fallbacks": prior["fallbacks"]} if "fallbacks" in prior else {}
            _set(raw, root, {"plugin": pid, "config": {}, **keep}, {})
            values = (
                settings["model"]
                if pid == page["chat_plugin"]
                else settings["plugins"].get(pid, {})
            )
            effective[root.lstrip("/")] = values
            prefix = _parts(root) + ("config",)
            allowed = {p: f for p, f in allowed.items() if not p.startswith(root + "/config/")}
            for field in model_fields(thaw(manifest["config"]), thaw(values), prefix=prefix):
                allowed[field["path"]] = field
    options = {choice["id"]: choice for choice in page["transcribers"]}
    arrays = {}
    collapse = {}

    # Resolve lower layers first when one plan also changes the model they supply.
    def layer_order(path):
        return 0 if path.startswith("/plugins/") else 1 if path.startswith("/model/") else 2

    for path in sorted(edits, key=layer_order):
        value = edits[path]
        field = allowed.get(path)
        if not field or not field["editable"]:
            raise APIError("config_not_editable", result={"reason": (field or {}).get("reason")})
        if path == DAILY_MINUTES and value is not RESET and (type(value) is not int or value < 0):
            raise _invalid(cid, path)
        if path == VIDEO_FETCHER and value is not None and value is not RESET:
            option = next((x for x in page["video_fetchers"] if x["id"] == value), None)
            if not option or not option["enabled"]:
                raise _invalid(cid, path, "not_enabled" if option else "fetcher_unavailable")
        if path == VIDEO_READER and value is not None and value is not RESET:
            reader = next((x for x in page["video_readers"] if x["id"] == value), None)
            if not reader or reader.get("reason"):
                raise _invalid(cid, path, (reader or {}).get("reason") or "reader_unavailable")
        if path == TRANSCRIBER and value is not None and value is not RESET:
            option = options.get(value) if isinstance(value, str) else None
            if not option or not option["enabled"] or option.get("reason"):
                raise _invalid(cid, path, (option or {}).get("reason") or "transcriber_unavailable")
        if "/config/" in path:
            if value is not RESET and not isinstance(value, str):
                raise _invalid(cid, path)
            path_parts = _parts(path)
            position = 2 if path_parts[0] == "plugins" else path_parts.index("config")
            prefix = _pointer(path_parts[:position])
            effective_config = thaw(effective.get(prefix.lstrip("/"), {}))
            sub = path_parts[position + 1 :]
            outer_array = None
            for index in range(1, len(sub)):
                array = _get(effective_config, sub[:index])
                if isinstance(array, list):
                    parts = _parts(prefix) + ("config",) + sub[:index]
                    arrays[parts] = array
                    if outer_array is None:
                        outer_array = (parts, sub[:index])
            if outer_array:
                parts, relative_array = outer_array
                layers = _lower_arrays(prefix, page, raw, manifests, report)
                lower = _inherited(layers, relative_array)
                if isinstance(lower, list):
                    arrays[parts] = lower
                if value is RESET:
                    value = _get(lower, sub[len(relative_array) :], RESET)
                    if not isinstance(value, str):
                        raise _invalid(cid, path)
                    collapse[parts] = lower
                    if _get(raw, parts, RESET) is RESET:
                        continue
        _set(raw, path, value, arrays)
    for parts, lower in collapse.items():
        if lower is not RESET and _get(raw, parts, RESET) == lower:
            _set(raw, _pointer(parts), RESET, {})
    return original


@dataclass
class Preview:
    source: bytes
    digest: str
    candidate: str
    edits: list
    items: list
    effect: str
    messages: list


def _appearance_notice(api, cid, config):
    from clytie.agent.appearance import cached_summary, load_appearance, read_previous
    from clytie.appearance import AppearanceFiles

    if not config.get("appearance", {}).get("self_check", True):
        return None
    files = AppearanceFiles(api.home, cid, api.clock)
    profile, _ = load_appearance(files)
    refs = profile.references[: config.get("vision", {}).get("max_images", 30)]
    if not refs or cached_summary(
        read_previous(files), profile.fingerprint, [r.number for r in refs]
    ):
        return None
    estimate = estimate_check(files, len(refs))
    return f"重启后，支持看图的聊天模型会检查形象资料，预计用量约 {estimate} token。"


def candidate(api, cid, page, data, *, actor, expected=None):
    if actor not in ("cli", "webui") or page not in ("models", "replies"):
        raise APIError("not_allowed")
    home = api.home
    identifier(cid)
    source = atomic_read(contained(home, home / "companions" / cid / "companion.yaml"))
    instance = atomic_read(contained(home, home / "clytie.local.yaml"))
    manifests = installed(home) if page == "models" else {}
    digest = hashlib.sha256(
        b"\0".join(
            [source, instance, canonical({pid: thaw(m.data) for pid, m in manifests.items()})]
        )
    ).hexdigest()
    if expected is not None and digest != expected:
        raise APIError("plan_stale", 409)
    edits = _changes(data)
    try:
        text = source.decode("utf8")
    except UnicodeError:
        raise APIError("config_not_writable") from None
    tree, previous = model_document(text)
    raw = deepcopy(previous)
    if page == "replies":
        before = _reply_fields(raw)
        for path, value in edits.items():
            if path not in before:
                raise APIError("config_not_editable")
            if value is not RESET and not isinstance(value, str):
                raise _invalid(cid, path)
            _set(raw, path, value, {})
    else:
        edits = _binding_edits(edits)
        report = load_home(home, _companion_source=(cid, source), _instance_source=instance)
        if not report.valid or cid not in report.plugin_configs:
            raise APIError("config_invalid")
        projection = models_view(home, cid, source=source, report=report, manifests=manifests)
        before = _model_edits(cid, projection, raw, edits, manifests, report)
    updated = model_source(text, tree, previous, raw)
    content = updated.encode("utf8")
    report = load_home(home, _companion_source=(cid, content), _instance_source=instance)
    if not report.valid or cid not in report.plugin_configs:
        raise APIError(
            "config_invalid",
            result={"errors": [config_error_field(home, error) for error in report.errors]},
        )
    after = (
        _reply_fields(raw)
        if page == "replies"
        else _index(models_view(home, cid, source=content, report=report, manifests=manifests), raw)
    )
    changes = []
    groups = {}
    messages = [MODEL_WARNING] if page == "models" else []
    if page == "models" and any(":" in k for k in report.plugin_configs[cid]):
        messages.append("后备后端的能力在重启时复核")
    for path in edits:
        old = before.get(path, {})
        new = after.get(path, {})
        changes.append(
            dict(
                path=path,
                before=old.get("value"),
                before_source=old.get("source"),
                after=new.get("value"),
                after_source=new.get("source"),
            )
        )
        pid = _parts(path)[1] if path.startswith("/plugins/") else None
        if pid not in groups:
            result = (
                "hot" if pid is not None and manifests[pid].data.get("hot_reload") else "restart"
            )
            groups[pid] = dict(
                target="plugin" if pid is not None else "core",
                id=pid,
                result=result if api.running(cid) else "stopped",
                changes=[],
            )
        groups[pid]["changes"].append(changes[-1])
    if any(e["path"].startswith("/model/config/") and e["before"] != e["after"] for e in changes):
        message = _appearance_notice(api, cid, report.plugin_configs[cid]["config"])
        if message:
            messages.append(message)
    items = list(groups.values())
    effect = "restart" if any(item["result"] == "restart" for item in items) else items[0]["result"]
    return Preview(source, digest, updated, changes, items, effect, messages)


async def apply_page(api, cid, plan_id, plan):
    def save():
        _history(api.home, cid)
        preview = candidate(
            api, cid, plan["page"], plan["data"], actor=plan["actor"], expected=plan["digest"]
        )

        def prepare(source):
            if source.encode("utf8") != preview.source:
                raise APIError("plan_stale", 409)
            return preview.candidate

        api.writer._save(cid, prepare)
        return preview

    preview = await asyncio.to_thread(save)
    items = []
    for item in preview.items:
        pid = item["id"]
        if item["result"] == "stopped":
            result = "saved"
        elif item["result"] == "restart":
            result = "restart_required"
        else:
            applied = await reload_saved(api, cid, pid, preview.candidate, reload_plugin=True)
            result = "applied" if applied else "saved_not_applied"
            api.svc.board.config_result(cid, pid, result)
        items.append({**item, "result": result})
    outcomes = {item["result"] for item in items}
    outcome = next(
        code
        for code in ("saved_not_applied", "restart_required", "applied", "saved")
        if code in outcomes
    )
    history = [
        {
            **item,
            "changes": [
                {**edit, "before": None, "after": None}
                if edit["path"] in REPLY_DEFAULTS and edit["path"] != "/replies/source"
                else edit
                for edit in item["changes"]
            ],
        }
        for item in items
    ]
    entry = dict(
        at=api.clock.now().isoformat(),
        actor=plan["actor"],
        plan_id=plan_id,
        result=outcome,
        items=history,
    )
    await asyncio.to_thread(append_history, api, cid, [entry])
    for item in items:
        api.svc.audit.append(
            "plugin_config",
            cid,
            result=item["result"],
            actor=plan["actor"],
            target={
                "target": item["target"],
                "id": item["id"],
                "paths": [change["path"] for change in item["changes"]],
            },
        )
    return {"result": outcome, "items": items}
