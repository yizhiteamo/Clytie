"""Resolve the profile separately for each model binding."""

import json
import re
from pathlib import PurePosixPath

from .presets import codex

FIELDS = {"{model}", "{effort}", "{instructions}", "{workdir}", "{schema}", "{images}", "{input}"}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
SESSION_LIMITS = {
    "session_cap_ratio": (2, 1, 10),
    "session_max_chars": (150_000, 10_000, 500_000),
    "session_idle_minutes": (30, 1, 1440),
    "max_sessions": (20, 1, 100),
}


def validate_selectors(selectors, require):
    require(isinstance(selectors, dict), "selectors")
    for key, item in selectors.items():
        prefix = "selectors." + key
        require(key in ("final", "usage", "error", "ignore_errors"), prefix)
        if key == "ignore_errors":
            require(isinstance(item, list), prefix)
            for i, pattern in enumerate(item):
                validate_regex(pattern, require, f"{prefix}[{i}]")
            continue
        if key == "error":
            require(isinstance(item, list), prefix)
        for i, selector in enumerate(item if key == "error" else [item]):
            path = f"{prefix}[{i}]" if key == "error" else prefix
            require(isinstance(selector, dict), path)
            for field in ("type", "path", "item_type"):
                if field == "item_type" and field not in selector:
                    continue
                v = selector.get(field)
                require(
                    isinstance(v, str) and all(part.strip() for part in v.split(".")),
                    path + "." + field,
                )
            if key == "usage":
                fields = selector.get("fields")
                require(isinstance(fields, dict) and fields, path + ".fields")
                for field, value in fields.items():
                    require(
                        field in codex.JSONL["usage"]["fields"]
                        and isinstance(value, str)
                        and all(part.strip() for part in value.split(".")),
                        path + ".fields." + field,
                    )


def validate_regex(pattern, require, path):
    require(isinstance(pattern, str) and pattern, path)
    try:
        re.compile(pattern, re.I)
    except re.error:
        require(False, path)


def profiles(config):
    result = {}
    for name, raw in config["profiles"].items():
        prefix = f"profiles.{name}."

        def require(ok, path):
            if not ok:
                raise ValueError(prefix + path)

        profile = dict(
            agent=False,
            allow_unisolated_agent=False,
            input="stdin",
            output="text",
            max_images=20,
            max_concurrent=2,
            wait_seconds=10,
        )
        if raw.get("preset") == "codex":
            profile.update(codex.DEFAULTS)
        profile.update(raw)
        if profile["output"] == "jsonl":
            defaults = codex.SELECTORS if raw.get("preset") == "codex" else codex.JSONL
            validate_selectors(raw.get("selectors", {}), require)
            profile["selectors"] = {**defaults, **raw.get("selectors", {})}
        else:
            require("selectors" not in raw, "selectors")
        for i, rule in enumerate(profile.get("errors", [])):
            validate_regex(rule.get("pattern"), require, f"errors[{i}].pattern")
        if "quota" in profile:
            quota = profile["quota"]
            require(
                isinstance(quota, dict) and quota.get("source") == "codex_rate_limits",
                "quota.source",
            )
            threshold = quota.get("min_remaining_ratio")
            require(
                "min_remaining_ratio" not in quota
                or (type(threshold) in (int, float) and 0 < threshold < 1),
                "quota.min_remaining_ratio",
            )
        runner = profile["runner"]
        kind = runner["kind"]
        if "resident" in raw:
            require(
                type(raw["resident"]) is bool
                and raw.get("preset") == "codex"
                and codex.SUPPORTS_RESIDENT
                and kind == "docker",
                "resident",
            )
        if "resident_restart_hours" in raw:
            hours = raw["resident_restart_hours"]
            require(
                raw.get("resident") and type(hours) is int and 1 <= hours <= 72,
                "resident_restart_hours",
            )
        for key, (default, low, high) in SESSION_LIMITS.items():
            if key in raw:
                value = raw[key]
                numeric = type(value) is int or (
                    key == "session_cap_ratio" and type(value) is float
                )
                require(raw.get("resident") and numeric and low <= value <= high, key)
            if raw.get("resident"):
                profile.setdefault(key, default)
        if "sessions" in raw:
            require(raw.get("resident") and type(raw["sessions"]) is bool, "sessions")
            if not raw["sessions"]:
                profile.pop("sessions")  # Preserve approvals for the default mode.
        if raw.get("resident"):
            profile.setdefault("resident_restart_hours", 6)
            require(
                all(t == codex.HOME for t in runner.get("volumes", {}).values()), "runner.volumes"
            )
        else:
            # The absent and explicit false cases retain existing approvals.
            profile.pop("resident", None)
        if kind == "wrapper":
            require(runner.get("prefix") and runner["prefix"][0].strip(), "runner.prefix")
        if kind == "docker":
            require(
                re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:_@/-]*", runner.get("image", "")),
                "runner.image",
            )
            targets = set()
            for volume, target in runner.get("volumes", {}).items():
                path = PurePosixPath(target)
                require(
                    NAME.fullmatch(volume)
                    and re.fullmatch(r"/[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*", target)
                    and ".." not in path.parts
                    and str(path) == target
                    and path.parts[1] not in {"exchange", "tmp", "work", "proc", "dev", "sys"}
                    and not any(
                        path == t or t in path.parents or path in t.parents for t in targets
                    ),
                    "runner.volumes." + volume,
                )
                targets.add(path)
        command = profile.get("command", ())
        require(command and command[0].strip() and not command[0].startswith("-"), "command")
        if raw.get("preset") != "codex":
            require("context_chars" in profile, "context_chars")
        for i, arg in enumerate(command):
            if arg in FIELDS:
                require(i > 0, f"command[{i}]")
                if arg == "{effort}":
                    require(command[i - 1].startswith("-"), f"command[{i}]")
            elif arg != "mcp_servers={}":
                require("{" not in arg and "}" not in arg, f"command[{i}]")
        for flag, field in [("schema_flag", "{schema}"), ("image_flag", "{images}")]:
            require((field in command) == bool(profile.get(flag)), flag)
        require((profile["input"] == "file") == ("{input}" in command), "input")
        result[name] = profile
    if "profile" in config and config["profile"] not in result:
        raise ValueError("profile")
    if "model" in config and "profile" not in config:
        raise ValueError("profile")
    return result


def expand(profile, folder, model, effort=None, *, schema=False, images=()):
    docker = profile["runner"]["kind"] == "docker"
    root = PurePosixPath("/exchange") if docker else folder
    paths = {
        "{workdir}": "/work" if docker else str(root),
        "{input}": str(root / "input.txt"),
        "{model}": model,
        "{instructions}": str(root / "instructions.md"),
        "{effort}": effort,
    }
    args = []
    for arg in profile["command"]:
        if arg == "{effort}" and effort is None:
            args.pop()
        elif arg == "{schema}":
            if schema:
                args.extend((profile["schema_flag"], str(root / "schema.json")))
        elif arg == "{images}":
            for image in images:
                args.extend((profile["image_flag"], str(root / image)))
        elif arg in ("{instructions}", "{effort}") and profile["command"] == codex.COMMAND:
            key = "model_instructions_file" if arg == "{instructions}" else "model_reasoning_effort"
            args.append(key + "=" + json.dumps(paths[arg], ensure_ascii=False))
        else:
            args.append(paths.get(arg, arg))
    return args
