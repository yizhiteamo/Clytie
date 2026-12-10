"""伴侣能调整的插件配置。清单、伴侣配置、计划和工具共用同一组规则。"""

import math
import re

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import Unresolvable

from . import _pointer, thaw
from .plugin_fields import _COMPLEX, _contains_private, _opaque, _private

_LIMITS = {
    "own_idea_per_day": 1,
    "owner_asked_per_day": 10,
    "cooldown_days": 3,
    "owner_lock_days": 7,
}
_TIME = re.compile("^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_NUMERIC = ("integer", "number")


def limits(self_config):
    return {key: int(self_config.get(key, default)) for key, default in _LIMITS.items()}


def _blocked(key, node):
    return (
        _private(key, node)
        or _opaque(node)
        or not isinstance(node.get("x-ui", {}), dict)
        or node.get("x-ui", {}).get("readonly")
        or _COMPLEX.intersection(node)
        or "$dynamicRef" in node
    )


def _kind(node):
    kind = node.get("type")
    if kind in (*_NUMERIC, "boolean"):
        return kind
    if kind == "string":
        if "enum" in node and all(isinstance(v, str) for v in node["enum"]):
            return "enum"
        pattern = node.get("pattern", "").replace(r"\d", "[0-9]").replace("(?:", "(")
        ui = node.get("x-ui")
        if (isinstance(ui, dict) and ui.get("widget") == "time") or pattern in (
            _TIME.pattern.replace("(?:", "("),
            "^[0-9]{2}:[0-9]{2}$",
        ):
            return "time"
    if kind == "array" and "minItems" in node and node["minItems"] == node.get("maxItems"):
        item = node.get("items")
        if isinstance(item, dict) and item.get("type") in _NUMERIC and not _blocked("", item):
            return "array"
    return None


def _inspect(schema):
    """只沿 properties 生成可写路径。对象标记不会穿过只读、敏感或复杂节点。"""
    fields = {}
    errors = []

    def visit(node, path, position, inherited=False, blocked=False):
        if not isinstance(node, dict):
            return
        marked = node.get("x-companion") == {"adjustable": True}
        ui = node.get("x-ui")
        model_field = isinstance(ui, dict) and "model" in ui
        if model_field and node.get("type") != "string":
            errors.append(((*position, "x-ui", "model"), "模型字段必须是字符串叶子"))
        if model_field and marked:
            errors.append(((*position, "x-companion"), "模型字段只能由主人修改"))
        active = (inherited or marked) and not model_field
        blocked = blocked or _blocked(path[-1] if path else "", node)
        group = node.get("type") == "object"
        kind = _kind(node)
        if not group and _contains_private(node):
            blocked = True
        if marked and (blocked or not (group or kind)):
            errors.append(((*position, "x-companion"), "只允许标记可调整的公开配置项"))
        elif active and kind and not blocked:
            number = node["items"] if kind == "array" else node
            if number.get("type") in _NUMERIC and not {"minimum", "maximum"} <= number.keys():
                location = (*position, "items") if kind == "array" else position
                errors.append((location, "可调整的数字必须有上下限"))
            elif path:
                fields[_pointer(path)] = node
        for key, child in node.get("properties", {}).items():
            visit(child, (*path, key), (*position, "properties", key), active, blocked or not group)
        # 这些位置没有独立可写的 JSON Pointer，仍需检查显式标记。
        for key in ("patternProperties", "dependentSchemas", "$defs", "definitions"):
            for name, child in node.get(key, {}).items():
                visit(child, path, (*position, key, name), blocked=True)
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            for i, child in enumerate(node.get(key, ())):
                visit(child, path, (*position, key, i), blocked=True)
        for key in (
            "items",
            "additionalProperties",
            "contains",
            "if",
            "then",
            "else",
            "not",
            "propertyNames",
            "unevaluatedItems",
            "unevaluatedProperties",
            "contentSchema",
        ):
            if key in node:
                visit(node[key], path, (*position, key), blocked=True)

    visit(schema, (), ())
    return fields, errors


def marker_errors(schema):
    return _inspect(schema)[1]


def adjustable_nodes(schema):
    return _inspect(thaw(schema))[0]


def _range(node, kind):
    if kind == "enum":
        return {"values": node["enum"]}
    if kind == "time":
        return {"earliest": "00:00", "latest": "23:59"}
    if kind == "boolean":
        return {}
    number = node["items"] if kind == "array" else node
    return {"min": number["minimum"], "max": number["maximum"]}


def adjustable_fields(schema, *, leaf_only=False):
    result = {}
    for pointer, node in adjustable_nodes(schema).items():
        kind = _kind(node)
        labels = []
        current = schema
        for part in pointer[1:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            current = current["properties"][key]
            labels.append(current.get("x-ui", {}).get("label") or current.get("title") or key)
        result[pointer] = {
            "kind": kind,
            "range": _range(node, kind),
            "label": labels[-1] if leaf_only else " · ".join(labels),
        }
    return result


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _time(value):
    return isinstance(value, str) and _TIME.fullmatch(value) is not None


def validate_rule(node, rule):
    node, rule = thaw(node), thaw(rule)
    if not isinstance(rule, dict) or type(rule.get("ask_first", False)) is not bool:
        return False
    if not isinstance(node, dict) or _blocked("", node):
        return False
    kind = _kind(node)
    if not kind:
        return False
    number = node["items"] if kind == "array" else node
    if number.get("type") in _NUMERIC and not {"minimum", "maximum"} <= number.keys():
        return False
    bounds = _range(node, kind)
    if rule.keys() - bounds.keys() - {"ask_first"}:
        return False
    allowed = {**bounds, **rule}
    if kind == "boolean":
        return True
    if kind == "enum":
        values = allowed["values"]
        return (
            isinstance(values, list)
            and bool(values)
            and all(v in bounds["values"] for v in values)
            and len(values) == len(set(values))
        )
    if kind == "time":
        low, high = allowed["earliest"], allowed["latest"]
        return _time(low) and _time(high) and low <= high
    low, high = allowed["min"], allowed["max"]
    return _number(low) and _number(high) and bounds["min"] <= low <= high <= bounds["max"]


def in_range(node, rule, value):
    """只检查单项，跨字段规则交给计划的完整配置校验。"""
    node, rule, value = thaw(node), thaw(rule), thaw(value)
    if not validate_rule(node, rule):
        return False
    try:
        if not Draft202012Validator(node, registry=Registry()).is_valid(value):
            return False
    except (Unresolvable, TypeError, ValueError, RecursionError):
        return False
    kind = _kind(node)
    allowed = {**_range(node, kind), **rule}
    if kind == "boolean":
        return type(value) is bool
    if kind == "enum":
        return value in allowed["values"]
    if kind == "time":
        return _time(value) and allowed["earliest"] <= value <= allowed["latest"]
    values = value if kind == "array" else [value]
    return all(_number(v) and allowed["min"] <= v <= allowed["max"] for v in values)


def allow_errors(self_config, enabled_manifests, bound):
    allow = self_config.get("allow", {})
    if not isinstance(allow, dict):
        return
    for pid, paths in allow.items():
        if pid not in enabled_manifests or pid in bound:
            yield (pid,), "必须是已启用且没有模型或平台绑定的插件", pid
            continue
        if not isinstance(paths, dict):
            continue
        nodes = adjustable_nodes(enabled_manifests[pid]["config"])
        for path, rule in paths.items():
            if path not in nodes:
                yield (pid, path), "必须指向插件标记为可调整的配置项", path
            elif not validate_rule(nodes[path], rule):
                yield (pid, path), "调整范围必须符合插件的类型和范围", rule
