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


def error_code(result, profile, errors, *, unexpected_item=False):
    stderr = result.stderr.decode("utf8", errors="replace")
    for rule in profile.get("errors", ()):
        if any(s and re.search(rule["pattern"], s, re.I) for s in [*errors, stderr]):
            return rule["code"]
    if unexpected_item:
        return "unexpected_error_item"
    if result.returncode or errors:
        return "cli_failed"
    return None


def parse_events(
    result, profile, stats, *, bait=False, selecting=False, failure=None, convert=None
):
    selectors = profile["selectors"]
    warnings = selectors.get("ignore_errors", ())
    stats.update(item_types=[], startup_warnings=0)
    # Only Codex defines a trustworthy end of a single selection turn.
    single_turn = selecting and profile.get("preset") == "codex"
    started = complete = ended = False
    final = None
    usage = None
    errors = []
    unexpected_item = False
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            failure = (
                failure
                or error_code(result, profile, errors, unexpected_item=unexpected_item)
                or "invalid_event"
            )
            break
        if not isinstance(event, dict):
            failure = failure or "invalid_event"
            break
        kind = event.get("type")
        if selecting and (refusal(event) or refusal(event.get("item"))):
            raise CheckFailed("invalid_response")
        if kind == "turn.started":
            started = True
        frozen = single_turn and ended
        if not frozen and kind == "turn.completed":
            complete = True
        if single_turn and kind in ("turn.completed", "turn.failed"):
            ended = True
        is_item = kind in ("item.started", "item.updated", "item.completed")
        item_type = lookup(event, "item.type")
        if (is_item and (bait or profile.get("agent"))) or item_type is not None:
            if not isinstance(item_type, str):
                failure = failure or "invalid_event"
                break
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
                if not single_turn:
                    raise CheckFailed("tool_activity")
                failure = failure or "tool_activity"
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
        if frozen:
            continue
        if matches(event, selectors["final"]):
            final = lookup(event, selectors["final"]["path"])
        if (sel := selectors.get("usage")) and matches(event, sel):
            value = lookup(event, sel["path"])
            usage = {
                k: n
                for k, path in sel["fields"].items()
                if type(n := lookup(value, path)) is int and n >= 0
            } or None
    reported = error_code(result, profile, errors, unexpected_item=unexpected_item)
    failure = failure or reported
    # An empty, clean completion is invalid even if thread cleanup failed.
    # A CLI error without an answer supplies no such evidence.
    if result.truncated or (bait and not complete) or (final is None and reported):
        raise CheckFailed(failure or "missing_final")
    # A complete bad choice vetoes fallback. A partial message cannot, and
    # successful validation never erases a transport or CLI failure.
    if failure and not (single_turn and complete):
        raise CheckFailed(failure)
    try:
        if not isinstance(final, str) or not final.strip():
            raise CheckFailed("missing_final")
        answer = convert(final, usage) if convert else (final, usage)
    except CheckFailed as exc:
        exc.backend_failure = failure
        raise
    if failure:
        raise CheckFailed(failure)
    return answer
