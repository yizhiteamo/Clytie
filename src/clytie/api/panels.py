"""Bound the retained portion of a panel before it crosses the companion pipe."""

import json
from datetime import datetime
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator

from clytie.config import repository_root

from .auth import APIError


@lru_cache(maxsize=1)
def _definitions():
    schema = files("clytie").joinpath("schemas", "api", "panel_data.json")
    if not schema.is_file():
        schema = repository_root() / "schemas/api/panel_data.json"
    return json.loads(schema.read_bytes())["$defs"]


def _bounded(value, schema):
    """Follow only the fixed schema, never recurse into arbitrary plugin objects."""
    if "$ref" in schema:
        schema = _definitions()[schema["$ref"].rsplit("/", 1)[1]]
    if schema.get("type") == "array" and isinstance(value, list):
        return [_bounded(v, schema["items"]) for v in value[: schema["maxItems"]]]
    if "properties" in schema and isinstance(value, dict):
        fields = schema["properties"]
        if value.keys() - fields.keys():
            raise ValueError("unexpected panel field")
        return {k: _bounded(v, fields[k]) for k, v in value.items()}
    if schema.get("format") == "date-time" and isinstance(value, str):
        if (
            len(value) > 200
            or "T" not in value
            or datetime.fromisoformat(
                value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
            ).tzinfo
            is None
        ):
            raise ValueError("invalid gallery timestamp")
    elif "maxLength" in schema and "pattern" not in schema and isinstance(value, str):
        return value[: schema["maxLength"]]
    return value


@lru_cache(maxsize=6)
def _validator(kind):
    defs = _definitions()
    return Draft202012Validator({"$defs": defs, **defs[kind]})


def validate_panel(kind, data):
    try:
        result = _bounded(data, _definitions()[kind])
        if not _validator(kind).is_valid(result):
            raise ValueError("invalid panel")
        if kind == "table" and any(len(row) != len(result["columns"]) for row in result["rows"]):
            raise ValueError("ragged table")
        return result
    except (ValueError, TypeError, KeyError, OverflowError):
        raise APIError("panel_invalid", 502) from None
