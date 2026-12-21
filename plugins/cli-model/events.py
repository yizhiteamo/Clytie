"""Shared JSONL decoder. Only bounded type names and counts enter diagnostic records."""

import json
import re
from dataclasses import dataclass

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
    stderr = result.stderr.decode("utf8", errors="replace") if result else ""
    for rule in profile.get("errors", ()):
        if any(s and re.search(rule["pattern"], s, re.I) for s in [*errors, stderr]):
            return rule["code"]
    if unexpected_item:
        return "unexpected_error_item"
    if (result and result.returncode) or errors:
        return "cli_failed"
    return None


_BROKEN_LINE = object()


def json_lines(data):
    # Each line stands alone. An undecodable fragment cannot supply an end marker.
    for line in data.splitlines():
        if line.strip():
            try:
                yield json.loads(line)
            except (ValueError, RecursionError):
                yield _BROKEN_LINE


@dataclass(repr=False)
class EventReport:
    """One pass over attributable events, independent of answer validation."""

    single_turn: bool
    complete: bool = False
    refused: bool = False
    has_final: bool = False
    final: object = None
    usage: dict | None = None
    reported: str | None = None
    failure: str | None = None

    def resolve(self, *, convert=None, failure=None, truncated=False, bait=False):
        failure = failure or self.failure or self.reported
        if self.refused:
            raise CheckFailed("invalid_response", backend_failure=failure)
        # A matched final with a missing body is evidence. No final and a CLI
        # error is not. A clean empty completion is invalid even on cleanup failure.
        if (bait and not self.complete) or (not self.has_final and self.reported):
            raise CheckFailed(failure or "missing_final")
        # stdout and stderr share the cap. A closed end object (even without LF)
        # can prove a bad choice, never a successful answer on a damaged stream.
        if truncated and not failure:
            raise CheckFailed("missing_final")
        if failure and not (self.single_turn and self.complete):
            raise CheckFailed(failure)
        try:
            if not isinstance(self.final, str) or not self.final.strip():
                raise CheckFailed("missing_final")
            answer = convert(self.final, self.usage) if convert else (self.final, self.usage)
        except CheckFailed as exc:
            exc.backend_failure = failure
            raise
        if failure:
            raise CheckFailed(failure)
        return answer


def collect_events(events, profile, stats, *, result=None, bait=False, selecting=False):
    selectors = profile["selectors"]
    warnings = selectors.get("ignore_errors", ())
    # The resident reader already tracks item types, including blocked tools.
    if result is not None:
        stats.update(item_types=[], startup_warnings=0)
    # Only Codex defines a trustworthy end of a single selection turn.
    single_turn = selecting and profile.get("preset") == "codex"
    report = EventReport(single_turn)
    started = ended = False
    errors = []
    unexpected_item = False
    for event in events:
        if not isinstance(event, dict):
            if event is _BROKEN_LINE and not report.failure:
                report.failure = error_code(
                    result, profile, errors, unexpected_item=unexpected_item
                )
            report.failure = report.failure or "invalid_event"
            if single_turn:
                continue
            break
        kind = event.get("type")
        blocked = selecting and (refusal(event) or refusal(event.get("item")))
        if blocked:
            if not single_turn:
                raise CheckFailed("invalid_response")
            report.refused = True
        if kind == "turn.started":
            started = True
        frozen = single_turn and ended
        if not frozen and kind == "turn.completed":
            report.complete = True
        if single_turn and kind in ("turn.completed", "turn.failed"):
            ended = True
        is_item = kind in ("item.started", "item.updated", "item.completed")
        item_type = lookup(event, "item.type")
        if (is_item and (bait or profile.get("agent"))) or item_type is not None:
            if not isinstance(item_type, str):
                report.failure = report.failure or "invalid_event"
                if single_turn:
                    continue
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
                report.failure = report.failure or "tool_activity"
        messages = [
            lookup(event, s["path"]) for s in selectors.get("error", ()) if matches(event, s)
        ]
        messages = [m for m in messages if isinstance(m, str) and m]
        if (
            messages
            and not started
            and not report.complete
            and all(any(re.search(p, m) for p in warnings) for m in messages)
        ):
            stats["startup_warnings"] += 1
            continue
        if item_type == "error" and not blocked:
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
            report.final = lookup(event, selectors["final"]["path"])
            report.has_final = single_turn or report.final is not None
        if (sel := selectors.get("usage")) and matches(event, sel):
            value = lookup(event, sel["path"])
            report.usage = {
                k: n
                for k, path in sel["fields"].items()
                if type(n := lookup(value, path)) is int and n >= 0
            } or None
    report.reported = error_code(result, profile, errors, unexpected_item=unexpected_item)
    return report


def parse_events(
    result, profile, stats, *, bait=False, selecting=False, failure=None, convert=None, report=None
):
    if report is None:
        report = collect_events(
            json_lines(result.stdout), profile, stats, result=result, bait=bait, selecting=selecting
        )
    return report.resolve(truncated=result.truncated, bait=bait, failure=failure, convert=convert)
