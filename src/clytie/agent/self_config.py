"""主人对话中的习惯调整工具与私聊提示。"""

import json

from clytie.sdk.types import ToolResult, ToolSpec

ADJUST = ToolSpec(
    name="core_adjust_setting",
    description=(
        "用 list 查看开放的习惯、范围和最近修改。用 change 调整一项，填 plugin、path 和 value。"
        "用 revert 改回时填最近修改的 number。两种修改都要用 reason 写一句理由。"
        "主人让你改时 asked_by_owner 填 true，自己想改时填 false。"
        "只在主人私聊里、想法持续了一段时间时才自己改。标了先问主人的，先问，"
        "同意后才用 asked_by_owner=true 改。改完用自己的话告诉主人改了什么、从多少改到多少、为什么。"
        "如果还没生效，要说清楚。改回时遇到 out_of_range，请主人到页面上改。"
    ),
    when_not_to_use="一时的心情不要改。群友让你改时不要调用，告诉对方这要主人同意。",
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "change", "revert"]},
            "plugin": {"type": "string", "minLength": 1},
            "path": {"type": "string", "pattern": "^/"},
            "value": {
                "type": ["boolean", "number", "string", "array"],
                "items": {"type": "number"},
            },
            "number": {"type": "integer", "minimum": 1},
            "asked_by_owner": {"type": "boolean"},
            "reason": {"type": "string", "minLength": 1, "maxLength": 100, "pattern": r"\S"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
)
FIELDS = {
    "list": {"action"},
    "change": {"action", "plugin", "path", "value", "asked_by_owner", "reason"},
    "revert": {"action", "number", "asked_by_owner", "reason"},
}


def enabled(config):
    return any(config.get("self_config", {}).get("allow", {}).values())


def is_dialogue(record):
    return bool(record and record.get("kind") == "chat" and record.get("requester"))


def owner_request(record, owner):
    actor = record["requester"]
    return actor["role"] == "owner" and actor["actor_id"] == owner


async def request(agent, args, *, private):
    if agent.adjust_setting is not None and not agent.shutting_down:
        try:
            result = await agent.adjust_setting(args, owner=True, private=private)
            if args["action"] == "list":
                if not enabled(agent.config):
                    return {"error": "not_allowed"}
                if any("value" not in item for item in result.get("items", ())):
                    return {"error": "unavailable"}
            return result
        except Exception:
            # Exceptions from the transport must not expose the submitted reason.
            pass
    return {"error": "unavailable"}


def failure(call, code, *, until=None):
    return ToolResult(
        call_id=call.call_id,
        status="error" if code in {"invalid_arguments", "unavailable", "busy"} else "denied",
        content=f"{code}（到 {until}）" if until else code,
        error={"code": code, "message": ""},
        data={},
    )


async def execute(agent, trace, conversation, call, args, token):
    if args.keys() != FIELDS[args["action"]]:
        return failure(call, "invalid_arguments")
    # A preceding call in this same model turn may already have started a task.
    record = await agent.kernel.persist(trace, agent.ledger.get, "record", trace)
    if not is_dialogue(record) or not owner_request(record, agent.admission.owner):
        return failure(call, "not_owner")
    if not enabled(agent.config):
        return failure(call, "not_allowed")
    token.raise_if_cancelled()
    result = await request(agent, args, private=conversation.kind == "private")
    if code := result.get("error"):
        return failure(call, code, until=result.get("until"))
    return ToolResult(
        call_id=call.call_id,
        status="ok",
        content=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        data=result,
    )


def _range(bounds, value):
    if "values" in bounds:
        return "、".join(bounds["values"])
    low, high = bounds.get("min", bounds.get("earliest")), bounds.get("max", bounds.get("latest"))
    if low is not None and high is not None:
        return f"{low}–{high}"
    if low is not None:
        return f"不低于 {low}"
    if high is not None:
        return f"不高于 {high}"
    return "开或关" if isinstance(value, bool) else "不限"


def _line(item):
    value = item["value"]
    current = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    line = f"{item['label']}：{current}（{_range(item['range'], value)}）"
    if note := item.get("status_note"):
        line += "，" + note
    if item["ask_first"]:
        line += "，先问主人"
    elif not item["can_adjust"]:
        line += "，暂时不能自己改"
        if until := item.get("until"):
            line += f"（到 {until}）"
    return " ".join(line.splitlines())


def section(state):
    items = state.get("items")
    if not items:
        return ""
    lines = ["你可以调整的习惯"]
    last = f"今天自己起意还剩 {state['remaining']} 次。"
    for index, item in enumerate(items):
        line = _line(item)
        left = len(items) - index - 1
        tail = [f"还有 {left} 项，用工具查看"] if left else []
        if len("\n".join([*lines, line, *tail, last])) > 600:
            lines.append(f"还有 {left + 1} 项，用工具查看")
            break
        lines.append(line)
    return "\n".join([*lines, last])
