"""配置字段的可见性和可编辑性。计划、页面和历史备份共用同一套规则。"""

import re

from clytie.config import thaw

_COMPLEX = {"oneOf", "anyOf", "allOf", "patternProperties", "$ref", "prefixItems"}
_PRIVATE = re.compile(
    r"(?:^|_)(?:credential|credentials|api_key|api_key_ref|password|secret|token|"
    r"conversation|conversations|conversation_id|account|platform_id|nickname|group_id|user_id)$",
    re.I,
)


def bindings(config):
    yield config.get("model", {})
    yield config.get("attention", {}).get("judge", {}).get("model") or {}
    yield config.get("memory", {}).get("recollect", {}).get("model") or {}
    yield from config.get("channels", ())


def _private(key, node):
    ui = node.get("x-ui")
    return bool(
        _PRIVATE.search(key)
        or node.get("x-clytie-secret")
        or node.get("x-clytie-sensitive")
        or (isinstance(ui, dict) and ui.get("hidden"))
    )


def _contains_private(node):
    if isinstance(node, dict):
        return (
            _private("", node)
            or (
                isinstance(node.get("properties"), dict)
                and any(_PRIVATE.search(k) for k in node["properties"])
            )
            or any(_contains_private(child) for child in node.values())
        )
    return isinstance(node, list) and any(_contains_private(item) for item in node)


def _opaque(node):
    # In a composition the visible declaration and its sensitive annotation may
    # be on different branches. Do not expose the values or permit writes.
    return _private("", node) or any(
        _contains_private(node[name])
        for name in (
            "allOf",
            "anyOf",
            "oneOf",
            "if",
            "then",
            "else",
            "dependentSchemas",
            "$defs",
            "definitions",
            "patternProperties",
        )
        if name in node
    )


def _shape(node, marked=False):
    if _COMPLEX.intersection(node):
        return "complex_field"
    kind = node.get("type")
    if kind in ("string", "boolean"):
        return None
    if kind in ("number", "integer") and "minimum" in node and "maximum" in node:
        return None
    if kind == "object" and node.get("properties"):
        return None
    if kind == "array":
        item = node.get("items", {})
        if (
            marked
            and isinstance(node.get("minItems"), int)
            and node["minItems"] == node.get("maxItems")
            and isinstance(item, dict)
            and item.get("type") in ("number", "integer")
            and _shape(item) is None
        ):
            return None
        if (
            isinstance(item, dict)
            and not _COMPLEX.intersection(item)
            and (
                item.get("type") == "string"
                or (item.get("enum") and all(isinstance(v, str) for v in item["enum"]))
            )
        ):
            return None
    return "complex_field"


def fields_for_schema(schema, prefix=(), inherited=None, *, marked=False):
    marked = marked or schema.get("x-companion") == {"adjustable": True}
    parent = inherited or _shape(schema)
    if _opaque(schema) or schema.get("x-ui", {}).get("readonly"):
        parent = parent or "readonly"
    for key, node in schema.get("properties", {}).items():
        parts = (*prefix, key)
        if not isinstance(node, dict):
            yield parts, "complex_field", False
            continue
        reason = parent
        if _private(key, node) or node.get("x-ui", {}).get("readonly"):
            reason = reason or "readonly"
        adjustable = marked or node.get("x-companion") == {"adjustable": True}
        reason = reason or _shape(node, adjustable)
        group = node.get("type") == "object" and _shape(node) is None
        if not group and _contains_private(node):
            reason = reason or "readonly"
        yield parts, reason, group
        if group:
            yield from fields_for_schema(node, parts, reason, marked=adjustable)


def editability(config, pid, enabled, schema):
    if any(binding.get("plugin") == pid for binding in bindings(config)):
        return False, "bound_config"
    if not enabled:
        return False, "not_enabled"
    reasons = [r for _, r, group in fields_for_schema(thaw(schema)) if not group]
    if None in reasons:
        return True, None
    return False, "complex_field" if "complex_field" in reasons else "readonly"


def project(schema, values):
    """Exclude private fields in every layer, including nested arrays and inline defaults."""
    result = {}
    if _opaque(schema):
        return result
    for key, node in schema.get("properties", {}).items():
        if not isinstance(node, dict) or _private(key, node):
            continue
        if key not in values:
            continue
        value = values[key]
        if node.get("properties") and isinstance(value, dict) and not _COMPLEX.intersection(node):
            result[key] = project(node, value)
        elif not _contains_private(node) and "$ref" not in node:
            result[key] = value
    return result


def public_schema(schema):
    if not isinstance(schema, dict):
        return schema
    if _opaque(schema):
        return {"type": schema.get("type", "object"), "x-ui": {"readonly": True}}
    # A schema default may itself contain a private descendant.
    node = dict(schema)
    if _contains_private(schema):
        node.pop("default", None)
        node.pop("examples", None)
        for name in ("$defs", "definitions", "if", "then", "else"):
            node.pop(name, None)
    if "properties" in node:
        properties = {}
        for key, child in node["properties"].items():
            if isinstance(child, dict) and (
                _private(key, child) or _contains_private(child) and not child.get("properties")
            ):
                properties[key] = {
                    "type": child.get("type", "string"),
                    "x-ui": {**child.get("x-ui", {}), "readonly": True},
                }
            else:
                properties[key] = public_schema(child)
        node["properties"] = properties
    return node
