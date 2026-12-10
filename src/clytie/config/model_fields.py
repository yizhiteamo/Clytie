"""Project only explicitly tagged, public model fields from effective plugin settings."""

from . import _pointer
from .plugin_fields import _opaque, _private

_MISSING = object()


def _at(value, path, default=None):
    for key in path:
        if isinstance(value, list) and isinstance(key, int) and 0 <= key < len(value):
            value = value[key]
        elif isinstance(value, dict) and key in value:
            value = value[key]
        else:
            return default
    return value


def model_fields(schema, effective, *, prefix, layers=(), overrides=None):
    fields = []

    def visit(node, path, readonly=False):
        key = str(path[-1]) if path else ""
        if not isinstance(node, dict) or _private(key, node) or _opaque(node):
            return
        if any(k in node for k in ("$ref", "$dynamicRef", "oneOf", "anyOf", "allOf")):
            return
        ui = node.get("x-ui", {})
        readonly = readonly or ui.get("readonly", False)
        kind = node.get("type")
        if kind == "object":
            for child_key, child in node.get("properties", {}).items():
                visit(child, (*path, child_key), readonly)
        elif kind == "array":
            items = _at(effective, path)
            if isinstance(items, list):
                for index in range(len(items)):
                    visit(node.get("items"), (*path, index), readonly)
        elif kind == "string" and "model" in ui:
            value = _at(effective, path, _MISSING)
            source = None
            if value is not _MISSING:
                source = next(
                    (
                        name
                        for name, layer in reversed(layers)
                        if _at(layer, path, _MISSING) is not _MISSING
                    ),
                    None,
                )
            fields.append(
                {
                    "path": _pointer((*prefix, *path)),
                    "label": ui.get("label") or node.get("title") or key,
                    "purpose": ui["model"]["purpose"],
                    "value": None if value is _MISSING else value,
                    "source": source,
                    "suggestions": list(ui.get("suggestions", [])),
                    "enum": list(node.get("enum", [])),
                    "editable": not readonly,
                    "resettable": not readonly and _at(overrides, path, _MISSING) is not _MISSING,
                    "reason": "readonly" if readonly else None,
                    "indices": [part for part in path if isinstance(part, int)],
                }
            )

    visit(schema, ())
    return fields
