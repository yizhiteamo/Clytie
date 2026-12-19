"""Shared JSONL decoder. Only bounded type names and counts enter diagnostic records."""

import json
import re

from .runner import CheckFailed


def lookup(event, path):
    for part in path.split("."):
        if not isinstance(event, dict):
            return None
        event = event.get(part)
    return event


def refusal(event):
    if not isinstance(event, dict):
        return False
    signals = (
        "refusal",
        "content_filter",
        "content_policy_violation",
        "safety",
        "safety_violation",
        "moderation_blocked",
    )
    return bool(event.get("refusal")) or any(
        isinstance(value, str) and value.lower() in signals
        for value in (
            lookup(event, k)
            for k in ("type", "code", "finish_reason", "status", "error.code", "error.type")
        )
    )


def matches(event, selector):
    return event.get("type") == selector["type"] and (
        "item_type" not in selector or lookup(event, "item.type") == selector["item_type"]
    )


def match_errors(result, profile, errors, *, unexpected_item=False):
    stderr = result.stderr.decode("utf8", errors="replace")
    for rule in profile.get("errors", ()):
        if any(s and re.search(rule["pattern"], s, re.I) for s in [*errors, stderr]):
            raise CheckFailed(rule["code"])
    if unexpected_item:
        raise CheckFailed("unexpected_error_item")
    if result.returncode or errors:
        raise CheckFailed("cli_failed")


def parse_events(result, profile, stats, *, bait=False, selecting=False):
    selectors = profile["selectors"]
    warnings = selectors.get("ignore_errors", ())
    stats.update(item_types=[], startup_warnings=0)
    started = complete = False
    final = None
    usage = None
    errors = []
    unexpected_item = False
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            match_errors(result, profile, errors, unexpected_item=unexpected_item)
            raise CheckFailed("invalid_event") from None
        if not isinstance(event, dict):
            raise CheckFailed("invalid_event")
        kind = event.get("type")
        if selecting and (refusal(event) or refusal(event.get("item"))):
            raise CheckFailed("invalid_response")
        if kind == "turn.started":
            started = True
        if kind == "turn.completed":
            complete = True
        is_item = kind in ("item.started", "item.updated", "item.completed")
        item_type = lookup(event, "item.type")
        if (is_item and (bait or profile.get("agent"))) or item_type is not None:
            if not isinstance(item_type, str):
                raise CheckFailed("invalid_event")
            safe_type = (
                item_type if re.fullmatch("[a-zA-Z][a-zA-Z0-9_.-]{0,63}", item_type) else "unknown"
            )
            if safe_type not in stats["item_types"]:
                stats["item_types"].append(safe_type)
            if (bait or profile.get("agent")) and item_type not in (
                "agent_message",
                "reasoning",
                "error",
            ):
                raise CheckFailed("tool_activity")
        messages = [
            lookup(event, s["path"]) for s in selectors.get("error", ()) if matches(event, s)
        ]
        messages = [m for m in messages if isinstance(m, str) and m]
        if (
            messages
            and not started
            and not complete
            and all(any(re.search(p, m) for p in warnings) for m in messages)
        ):
            stats["startup_warnings"] += 1
            continue
        if item_type == "error":
            if bait:
                raise CheckFailed("unexpected_error_item")
            # A later error or turn.failed can carry the specific rejection.
            unexpected_item = True
        errors.extend(messages)
        if (
            bait
            and not is_item
            and kind not in ("thread.started", "turn.started", "turn.completed")
        ):
            raise CheckFailed("unexpected_event")
        if matches(event, selectors["final"]):
            final = lookup(event, selectors["final"]["path"])
        if (sel := selectors.get("usage")) and matches(event, sel):
            value = lookup(event, sel["path"])
            usage = {
                k: n
                for k, path in sel["fields"].items()
                if type(n := lookup(value, path)) is int and n >= 0
            } or None
    match_errors(result, profile, errors, unexpected_item=unexpected_item)
    if (
        result.truncated
        or (bait and not complete)
        or not isinstance(final, str)
        or not final.strip()
    ):
        raise CheckFailed("missing_final")
    return final, usage
