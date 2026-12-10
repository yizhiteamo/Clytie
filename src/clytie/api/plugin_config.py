"""插件配置的只读投影和短期计划。只允许修改 Schema 中可编辑的叶子。"""

import asyncio
import hashlib
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from clytie.config import _default_config, _pointer, deep_merge, load_home, thaw
from clytie.config.model_fields import model_fields
from clytie.config.plugin_fields import (
    editability,
    fields_for_schema,
    project,
    public_schema,
)
from clytie.config.plugin_history import plugin_entry, read_history
from clytie.config.self_config import adjustable_fields, adjustable_nodes, limits, validate_rule
from clytie.plugin_host.manifests import Manifest
from clytie.plugin_host.snapshots import atomic_write, canonical, contained, identifier

from .auth import APIError
from .config_write import config_error_field, proposal_source

GET = "/companions/<cid>/config/plugins/<pid>"
PLAN = GET + "/plan"
APPLY = "/companions/<cid>/config/apply"
SUMMARY = "/companions/<cid>/self-config"
ROUTES = {GET, PLAN, APPLY, SUMMARY}


def _lookup(layers, parts):
    for source, value in reversed(layers.items()):
        for key in parts:
            if not isinstance(value, dict) or key not in value:
                break
            value = value[key]
        else:
            return source, value
    return None, None


@dataclass
class _Document:
    source: bytes
    digest: str
    manifest: Manifest
    layers: dict
    bindings: list
    fields: dict
    editable: bool
    reason: str | None
    self_config: dict


def digest_for(source, instance, manifest):
    return hashlib.sha256(
        b"\0".join((source, instance, canonical(thaw(manifest.data))))
    ).hexdigest()


def _document(home, cid, pid, *, expected=None):
    from .plugin_details import configured, installed

    identifier(cid)
    identifier(pid)
    manifest = installed(home).get(pid)
    if not manifest:
        raise APIError("plugin_unavailable", 404)
    path = contained(home, home / "companions" / cid / "companion.yaml")
    source = path.read_bytes()
    instance = contained(home, home / "clytie.local.yaml").read_bytes()
    digest = digest_for(source, instance, manifest)
    if expected is not None and digest != expected:
        raise APIError("plan_stale", 409)
    report = load_home(home, _companion_source=(cid, source), _instance_source=instance)
    if cid not in report.plugin_configs:
        raise APIError("config_invalid")
    config = thaw(report.plugin_configs[cid]["config"])
    schema = thaw(manifest.data["config"])
    defaults, _ = _default_config(schema, manifest.path)
    layers = {
        "default": defaults,
        "instance": thaw(report.instance.get("plugins", {}).get(pid, {}).get("config", {})),
        "companion": config.get("plugins", {}).get(pid, {}).get("config", {}),
    }
    editable, reason = editability(config, pid, configured(config, pid), schema)
    bound = []
    if reason == "bound_config":
        settings = report.plugin_configs[cid]
        channels = [
            (item, settings["channels"][index])
            for index, item in enumerate(config.get("channels", ()))
            if item["plugin"] == pid
        ]
        if channels:
            role = "channel"
            units = channels
        else:
            role = "model"
            primary = config.get("model", {})
            choices = (
                (primary, "model"),
                (config.get("attention", {}).get("judge", {}).get("model"), "attention_model"),
                (config.get("memory", {}).get("recollect", {}).get("model"), "recollect_model"),
            )
            item, unit = next(
                (item, unit) for item, unit in choices if item and item["plugin"] == pid
            )
            units = [(item, settings[unit])]
        for index, (item, effective) in enumerate(units, start=1):
            unit_layers = {**layers, "bound": item.get("config", {})}
            bound.append(
                {
                    "index": index,
                    "role": role,
                    "effective": project(schema, thaw(effective or {})),
                    "sources": {
                        _pointer(parts): _lookup(unit_layers, parts)[0]
                        for parts, _, _ in fields_for_schema(schema)
                    },
                }
            )
        # The general projection describes the primary unit, including its fourth layer.
        layers["bound"] = units[0][0].get("config", {})
    fields = {}
    for parts, why, group in fields_for_schema(schema, inherited=reason):
        fields[_pointer(parts)] = {
            "source": _lookup(layers, parts)[0],
            "editable": not why and not group,
            "reason": why,
        }
    return _Document(
        source,
        digest,
        manifest,
        layers,
        bound,
        fields,
        editable,
        reason,
        config.get("self_config", {}),
    )


def _history(home, cid):
    path = contained(home, home / "companions" / cid / "config-history/changes.jsonl")
    if not path.exists():
        return path, []
    try:
        return path, read_history(path.read_bytes())
    except (OSError, ValueError):
        raise APIError("config_not_writable") from None


def view(home, cid, pid):
    doc = _document(home, cid, pid)
    schema = thaw(doc.manifest.data["config"])
    public = {name: project(schema, values) for name, values in doc.layers.items()}
    visible = {
        _pointer(parts) for parts, why, group in fields_for_schema(schema) if not why and not group
    }
    _, records = _history(home, cid)
    rules = doc.self_config.get("allow", {}).get(pid, {})
    adjustable = {}
    for pointer, field in adjustable_fields(schema, leaf_only=True).items():
        if not doc.fields.get(pointer, {}).get("editable"):
            continue
        latest = next(
            (
                {k: row[k] for k in ("actor", "requested_by", "reason") if k in row}
                for entry in reversed(records)
                if (row := plugin_entry(entry, pid))
                and any(edit["path"] == pointer for edit in row["changes"])
            ),
            None,
        )
        adjustable[pointer] = dict(**field, allow=rules.get(pointer), last_change=latest)
    visible.update(f"self_config.allow.{pid}.{p}" for p in adjustable)
    history = []
    model_paths = None
    for entry in reversed(records):
        row = plugin_entry(entry, pid)
        if row is None:
            continue
        if "items" in entry:
            if model_paths is None:
                model_paths = {
                    field["path"]
                    for field in model_fields(
                        schema, thaw(deep_merge(*doc.layers.values())), prefix=()
                    )
                    if field["editable"]
                }
            allowed = model_paths
        else:
            allowed = visible
        if all(change["path"] in allowed for change in row["changes"]):
            history.append(row)
        if len(history) == 5:
            break
    return {
        "schema": public_schema(schema),
        "layers": public,
        "bindings": doc.bindings,
        "effective": thaw(deep_merge(*public.values())),
        "fields": doc.fields,
        "editable": doc.editable,
        "reason": doc.reason,
        "history": history,
        "adjustable": adjustable,
        "limits": limits(doc.self_config),
    }


def _candidate(home, cid, pid, data, *, actor, check=None, expected=None):
    doc = _document(home, cid, pid, expected=expected)
    layers = doc.layers
    changes, reset = data.get("changes", {}), data.get("reset", [])
    scopes = data.get("self_config", {})
    if (
        actor not in ("webui", "cli", "companion")
        or data.keys() - {"changes", "reset", "self_config"}
        or not isinstance(scopes, dict)
        or ("self_config" in data and actor != "webui")
        or (actor == "companion" and (not check or reset))
        or not isinstance(changes, dict)
        or not isinstance(reset, list)
        or not all(isinstance(k, str) for k in reset)
        or not (changes or reset or scopes)
        or changes.keys() & set(reset)
        or len(set(reset)) != len(reset)
    ):
        raise APIError("invalid_request")
    edits = []
    for path in [*changes, *reset]:
        field = doc.fields.get(path, {})
        if not field.get("editable"):
            raise APIError(
                "config_not_editable",
                result={
                    "path": path,
                    "reason": field.get("reason") or doc.reason or "complex_field",
                },
            )
        parts = [p.replace("~1", "/").replace("~0", "~") for p in path.split("/")[1:]]
        previous, before = _lookup(layers, parts)
        target = layers["companion"]
        for key in parts[:-1]:
            target = target.setdefault(key, {}) if path in changes else target.get(key, {})
        if path in changes:
            target[parts[-1]] = changes[path]
        else:
            target.pop(parts[-1], None)
        current, after = _lookup(layers, parts)
        edits.append(
            dict(
                path=path, before_source=previous, before=before, after_source=current, after=after
            )
        )
    if scopes:
        nodes = adjustable_nodes(doc.manifest.data["config"])
        allow = doc.self_config.setdefault("allow", {})
        rules = allow.setdefault(pid, {})
        for pointer, rule in scopes.items():
            if pointer not in nodes or not doc.fields.get(pointer, {}).get("editable"):
                raise APIError("config_not_editable", result={"path": pointer})
            if rule is not None and not validate_rule(nodes[pointer], rule):
                raise APIError(
                    "config_invalid",
                    result={
                        "path": pointer,
                        "errors": [
                            {
                                "file": f"companions/{cid}/companion.yaml",
                                "code": "config_invalid",
                                "pointer": _pointer(("self_config", "allow", pid, pointer)),
                            }
                        ],
                    },
                )
            before = rules.get(pointer)
            if rule is None:
                rules.pop(pointer, None)
            else:
                rules[pointer] = rule
            edits.append(
                dict(
                    path=f"self_config.allow.{pid}.{pointer}",
                    before=before,
                    after=rule,
                    before_source="companion" if before is not None else None,
                    after_source="companion" if rule is not None else None,
                )
            )
        if not rules:
            allow.pop(pid, None)
    if check:
        check(actor, cid, pid, edits)
    candidate = proposal_source(
        doc.source.decode("utf8"),
        pid,
        None,
        layers["companion"] if changes or reset else None,
        exact=True,
        self_config=doc.self_config if scopes else None,
    )
    report = load_home(home, _companion_source=(cid, candidate.encode("utf8")))
    if not report.valid or cid not in report.plugin_configs:
        raise APIError(
            "config_invalid",
            result={"errors": [config_error_field(home, error) for error in report.errors]},
        )
    return doc, candidate, edits


async def reload_saved(api, cid, pid, candidate, *, reload_plugin):
    try:
        response = await api.transfer(
            cid,
            "config/reload",
            {
                "pid": pid,
                "sha256": hashlib.sha256(candidate.encode("utf8")).hexdigest(),
                "reload_plugin": reload_plugin,
            },
        )
        return response.get("outcome") == "applied"
    except Exception:
        return False


def append_history(api, cid, entries):
    with api.writer._commit():
        path, records = _history(api.home, cid)
        records.extend(entries)
        atomic_write(path, b"".join(canonical(row) + b"\n" for row in records[-200:]))


class PluginConfig:
    def __init__(self, management):
        self.api = management
        self.plans = {}
        self.expired = deque(maxlen=1024)

    async def plan(self, cid, pid, data, *, actor, check=None, expected=None):
        doc, _, edits = await asyncio.to_thread(
            _candidate, self.api.home, cid, pid, data, actor=actor, check=check, expected=expected
        )
        plan_id = self._remember(cid, pid, data, actor, doc.digest)
        plugin_change = bool(data.get("changes") or data.get("reset"))
        effect = (
            ("hot" if not plugin_change or doc.manifest.data.get("hot_reload") else "restart")
            if self.api.running(cid)
            else "stopped"
        )
        return dict(plan_id=plan_id, changes=edits, effect=effect)

    async def plan_page(self, cid, page, data, *, actor):
        from .model_plans import candidate

        preview = await asyncio.to_thread(candidate, self.api, cid, page, data, actor=actor)
        plan_id = self._remember(cid, None, data, actor, preview.digest, page=page)
        return dict(
            plan_id=plan_id,
            changes=preview.edits,
            effect=preview.effect,
            items=preview.items,
            messages=preview.messages,
        )

    def _remember(self, cid, pid, data, actor, digest, *, page=None):
        now = self.api.clock.now()
        for key, plan in list(self.plans.items()):
            if plan["expires"] <= now:
                self.expired.append(key)
                del self.plans[key]
        plan_id = uuid4().hex
        self.plans[plan_id] = dict(
            cid=cid,
            pid=pid,
            data=thaw(data),
            actor=actor,
            digest=digest,
            page=page,
            expires=now + timedelta(minutes=10),
        )
        return plan_id

    async def apply(self, cid, data, *, actor, check=None, requested_by=None, reason=None):
        if actor == "companion" and (
            requested_by not in ("owner", "companion")
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 100
        ):
            raise APIError("invalid_request")
        if set(data) != {"plan_id"} or not isinstance(data["plan_id"], str):
            raise APIError("invalid_request")
        plan_id = data["plan_id"]
        if plan_id in self.expired:
            raise APIError("plan_expired", 409)
        plan = self.plans.get(plan_id)
        if not plan or plan["cid"] != cid or plan["actor"] != actor:
            raise APIError("plan_stale", 409)
        del self.plans[plan_id]
        api = self.api
        if api.clock.now() >= plan["expires"]:
            raise APIError("plan_expired", 409)
        if plan["page"]:
            from .model_plans import apply_page

            return await apply_page(api, cid, plan_id, plan)
        pid = plan["pid"]

        def save():
            _history(api.home, cid)
            doc, candidate, edits = _candidate(
                api.home, cid, pid, plan["data"], actor=actor, check=check, expected=plan["digest"]
            )

            def prepare(source):
                if doc.source != source.encode("utf8"):
                    raise APIError("plan_stale", 409)
                return candidate

            api.writer._save(cid, prepare)
            return candidate, edits, doc.manifest.data

        candidate, edits, manifest = await asyncio.to_thread(save)
        plugin_change = any(edit["path"].startswith("/") for edit in edits)
        reload_plugin = plugin_change and manifest.get("hot_reload", False)
        if not api.running(cid):
            result = "saved_not_applied" if actor == "companion" else "saved"
        elif not reload_plugin and not plan["data"].get("self_config"):
            result = "restart_required"
        else:
            applied = await reload_saved(api, cid, pid, candidate, reload_plugin=reload_plugin)
            result = "applied" if applied else "saved_not_applied"
            if applied and plugin_change and not reload_plugin:
                result = "restart_required"
            if reload_plugin or not applied:
                api.svc.board.config_result(cid, pid, result)
        entry = dict(
            at=api.clock.now().isoformat(),
            actor=actor,
            plugin_id=pid,
            plan_id=plan_id,
            result=result,
            changes=edits,
            **(dict(requested_by=requested_by, reason=reason) if actor == "companion" else {}),
        )
        await asyncio.to_thread(append_history, api, cid, [entry])
        if actor == "companion":
            label = adjustable_fields(manifest["config"])[edits[0]["path"]]["label"]
            api.svc.board.setting_adjusted(cid, manifest["name"], label, edits[0], requested_by)
        api.svc.audit.append(
            "plugin_config",
            cid,
            result=result,
            actor=actor,
            target={"pid": pid, "paths": [item["path"] for item in edits]},
        )
        return {"result": result}
