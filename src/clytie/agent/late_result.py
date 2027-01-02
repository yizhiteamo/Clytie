"""Project only the retained copy of a late model turn."""

from dataclasses import dataclass, field

from clytie.config import thaw
from clytie.kernel.projection import redact
from clytie.sdk.types import ModelRequest, ToolSpec

from . import self_config
from .routing import Call
from .tool_selection import ToolSelection
from .video import WATCH, watch_audit_schema

_MARK = "x-clytie-sensitive"
_REFS = {"$ref", "$dynamicRef", "$recursiveRef"}
_INACTIVE = object()


def has_adjustment(turns):
    return any(call.tool == self_config.ADJUST.name for turn in turns for call in turn.tool_calls)


def _has_marker_or_ref(node):
    if isinstance(node, list):
        return any(map(_has_marker_or_ref, node))
    if not isinstance(node, dict):
        return False
    return (
        bool(_REFS & node.keys())
        or node.get(_MARK, False) is not False
        or any(map(_has_marker_or_ref, node.values()))
    )


def _check_branches(keyword, branches, value):
    if not isinstance(branches, list):
        raise ValueError
    # Only an explicit object/array alternative can explain a shape mismatch.
    # Check its declaration for opaque paths too. redact still sees every branch.
    other = None
    if keyword != "allOf" and isinstance(value, (dict, list)):
        shape = "object" if isinstance(value, dict) else "array"
        if any(isinstance(b, dict) and b.get("type") == shape for b in branches):
            other = "array" if shape == "object" else "object"
    for branch in branches:
        alternate = other is not None and isinstance(branch, dict) and branch.get("type") == other
        _check_paths(branch, value, alternate=alternate)


def _check_paths(schema, value, *, alternate=False):
    """Reject markers that the ledger's redact cannot reach on this JSON shape."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict) or type(schema.get(_MARK, False)) is not bool:
        raise ValueError
    declaration_only = alternate or value is _INACTIVE
    for key, child in schema.items():
        if key == "properties" and not isinstance(child, dict):
            raise ValueError
        if key in ("oneOf", "anyOf", "allOf"):
            _check_branches(key, child, _INACTIVE if declaration_only else value)
        elif key == "properties" and isinstance(value, dict):
            for name in value.keys() & child.keys():
                _check_paths(child[name], value[name])
        elif key == "items" and isinstance(value, list):
            for item in value:
                _check_paths(child, item)
        elif declaration_only and key == "properties":
            for sub in child.values():
                _check_paths(sub, _INACTIVE)
        elif declaration_only and key == "items":
            _check_paths(child, _INACTIVE)
        elif key in _REFS or _has_marker_or_ref(child):
            raise ValueError


@dataclass
class ReplyCall(Call):
    # Stable tools may include non-callable names. Keep the two declarations
    # separate, and replace the dispatched snapshot on each actual fallback.
    execution_tools: tuple[ToolSpec, ...] = field(default=(), repr=False)
    selection: ToolSelection | None = field(default=None, repr=False)
    sent_request: ModelRequest | None = field(default=None, repr=False)
    sent_tools: tuple[ToolSpec, ...] = field(default=(), repr=False)
    image_schemas: dict = field(default_factory=dict, repr=False)

    def _arguments(self, name, arguments):
        try:
            (spec,) = (s for s in self.sent_tools if s.name == name)
            if any(s.parameters != spec.parameters for s in self.execution_tools if s.name == name):
                return {}
            schemas = [thaw(spec.parameters)]
            if name == WATCH.name:
                schemas.append(watch_audit_schema())
            if name in self.image_schemas:
                schemas.append(thaw(self.image_schemas[name]))
            projected = arguments
            for schema in schemas:
                _check_paths(schema, arguments)
                projected = redact(projected, schema)
            return projected if isinstance(projected, dict) else {}
        except (ValueError, TypeError, RecursionError):
            # ToolCall.arguments is an object. Keep the call without any values.
            return {}

    def late_content(self, messages, result, *, prior_adjustment=False):
        if prior_adjustment or has_adjustment((*messages, result)):
            return result.model_dump(mode="json", include={"finish", "usage"})
        content = result.model_dump(mode="json")
        for call in content["tool_calls"]:
            call["arguments"] = self._arguments(call["tool"], call["arguments"])
        return content
