"""B20 的对话入口，守护进程的调用由离线回调替代。"""

import asyncio
import json

import pytest

from clytie.agent.late_result import ReplyCall
from clytie.agent.policy import text_parts
from clytie.sdk import CancelToken
from clytie.sdk.types import ChatMessage, ModelTurn

from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import event, finish, make_agent
from .test_agent_model_usage import direct
from .test_feed_agent import FeedChannel
from .test_memory_agent import tool

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")

NAME = "core_adjust_setting"
HEADING = "你可以调整的习惯"
ITEM = {
    "plugin": "chat-timing",
    "path": "/activity",
    "label": "接话积极程度",
    "value": "low",
    "range": {"values": ["low", "medium"]},
    "ask_first": True,
    "can_adjust": False,
    "reason": "ask_first",
    "until": None,
}
CHANGE = {
    "action": "change",
    "plugin": ITEM["plugin"],
    "path": ITEM["path"],
    "value": "medium",
    "asked_by_owner": True,
    "reason": "fictional private reason",
}


@pytest.fixture
async def dialogue(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    agent.config["self_config"] = {"allow": {ITEM["plugin"]: {ITEM["path"]: {}}}}
    calls = []

    async def adjust(args, *, owner, private):
        calls.append((args, owner, private))
        if args["action"] == "list":
            return {"items": [ITEM], "remaining": 1, "recent": []}
        return {"before": "low", "after": "medium", "result": "applied"}

    agent.adjust_setting = adjust
    try:
        yield agent, model, calls
    finally:
        await finish(agent)


async def reply(agent, **kwargs):
    trace = await agent.receive(event(agent, mention=True, **kwargs))
    await agent.drain()
    return trace


def names(request):
    return {spec.name for spec in request.tools}


def tool_result(request):
    return [text_parts(msg.parts) for msg in request.messages if msg.role == "tool"][-1]


async def test_group_tools_stable_owner_only_and_no_reason_in_ledger(dialogue):
    agent, model, calls = dialogue
    for role in ("owner", "member"):
        model.turns.append(tool(NAME, **CHANGE))
        trace = await reply(agent, scene="public_group", role=role)
        assert agent.ledger.get("record", trace)["kind"] == "chat"
    owner, changed, member, denied = model.requests
    assert NAME in names(owner) and owner.tools == member.tools
    assert NAME in owner.callable_tools and NAME not in member.callable_tools
    assert json.loads(tool_result(changed))["result"] == "applied"
    assert tool_result(denied) == "not_owner"
    assert all(HEADING not in str(req.messages) for req in model.requests)
    assert calls == [(CHANGE, True, False)]
    audits = [
        r for r in agent.ledger.rows("audit") if r["kind"] == "core.tool" and r["tool"] == NAME
    ]
    assert [row["result"] for row in audits] == ["ok", "not_owner"]
    assert "medium" not in str(audits)
    for table in ("audit", "record", "invocation"):
        assert CHANGE["reason"] not in str(agent.ledger.rows(table))
    assert CHANGE["reason"] not in str(agent.log.entries)


@pytest.mark.parametrize("role,actor", [("member", "member"), ("owner", "member")])
async def test_private_sender_needs_owner_role_and_identity(dialogue, role, actor):
    agent, model, calls = dialogue
    model.turns.append(tool(NAME, action="list"))
    await reply(agent, role=role, actor=actor)
    first, denied = model.requests
    assert NAME in names(first) and NAME not in first.callable_tools
    assert HEADING not in str(first.messages)
    assert tool_result(denied) == "not_owner" and not calls


async def test_group_list_and_failed_change_report_service_facts(dialogue):
    agent, model, _ = dialogue
    listing = {"items": [ITEM], "recent": [{"number": 119}], "remaining": 1}

    async def adjust(args, *, owner, private):
        assert owner and not private
        return listing if args["action"] == "list" else {"error": "cooldown", "until": "2027-01-04"}

    agent.adjust_setting = adjust
    model.turns.extend([tool(NAME, action="list"), tool(NAME, **CHANGE)])
    await reply(agent, scene="public_group")
    _, listed, denied = model.requests
    assert json.loads(tool_result(listed)) == listing
    assert all(value in tool_result(denied) for value in ("cooldown", "2027-01-04"))


async def test_private_prompt_stable_and_reloaded_allowlist(dialogue):
    agent, model, calls = dialogue
    for enabled in (False, True, True, False):
        agent.config["self_config"]["allow"] = {"chat-timing": {"/activity": {}}} if enabled else {}
        await reply(agent)
        req = model.requests[-1]
        assert (NAME in names(req)) == (NAME in req.callable_tools) == enabled
        assert (HEADING in str(req.messages)) == enabled
        agent.clock.advance(60)
    first, second = model.requests[1:3]
    for req in (first, second):
        prefix = [text_parts(m.parts) for m in req.messages[:2] if m.role == "system"]
        assert HEADING in prefix[-1] and "接话积极程度" in prefix[-1]
        assert "先问主人" in prefix[-1] and "medium" in prefix[-1]
        assert NAME not in prefix[0]
    assert first.messages[:2] == second.messages[:2]
    assert calls == [({"action": "list"}, True, True)] * 2


async def test_revocation_during_listing_drops_stale_context_and_callable_tool(dialogue):
    agent, model, _ = dialogue

    async def revoke(args, *, owner, private):
        agent.config["self_config"]["allow"] = {}
        return {"items": [ITEM], "remaining": 1, "recent": []}

    agent.adjust_setting = revoke
    await reply(agent)
    [request] = model.requests
    assert NAME not in names(request) and NAME not in request.callable_tools
    assert HEADING not in str(request.messages)


async def test_listing_missing_file_value_does_not_break_reply(dialogue):
    agent, model, _ = dialogue

    async def offline(args, *, owner, private):
        item = ITEM.copy()
        item.pop("value")
        return {"items": [item], "remaining": 1, "recent": []}

    agent.adjust_setting = offline
    model.turns.append(tool(NAME, action="list"))
    await reply(agent)
    assert len(model.requests) == 2
    assert tool_result(model.requests[-1]) == "unavailable"
    assert HEADING not in str(model.requests[0].messages)


async def test_private_prompt_budget_and_lock_dates(dialogue):
    agent, model, _ = dialogue
    items = [
        {
            **ITEM,
            "label": f"休息时间{i}",
            "value": "09:30",
            "range": {"earliest": "08:00", "latest": "10:00"},
            "ask_first": False,
            "reason": "owner_recent",
            "until": "2027-01-03",
        }
        for i in range(80)
    ]

    async def listing(args, *, owner, private):
        return {"items": items, "remaining": 3, "recent": []}

    agent.adjust_setting = listing
    await reply(agent)
    [section] = [
        text_parts(m.parts) for m in model.requests[0].messages if HEADING in text_parts(m.parts)
    ]
    assert len(section) <= 600 and section.startswith(HEADING)
    shown = section.count("休息时间")
    assert 0 < shown < len(items)
    assert f"还有 {len(items) - shown} 项，用工具查看" in section
    assert "休息时间0" in section and "休息时间79" not in section
    assert all(s in section for s in ("09:30", "08:00", "10:00", "暂时不能自己改", "2027-01-03"))
    assert "3 次" in section.splitlines()[-1]


def enable_feed(agent):
    channel = FeedChannel(agent.clock)
    agent.kernel.delivery.channels["fake"] = channel
    agent.config["feed"] = {
        "account": "fake",
        "scene": "public_group",
        "visibility": "public",
        "max_chars": 30,
    }
    agent.kernel.delivery.feed_config = agent.config["feed"]
    return channel


async def test_proactive_feed_and_background_tasks_exclude_adjustments(dialogue):
    agent, model, calls = dialogue
    await agent.submit("owner_private", topic="fictional topic", reason="test", tools=True)
    await agent.drain()
    enable_feed(agent)
    await agent.submit_feed(topic="paper", reason="test", tools=True, plugin_id="social-feed")
    await agent.drain()
    both = tool("echo", text="fictional output")
    both["tool_calls"].append({**tool(NAME, **CHANGE)["tool_calls"][0], "call_id": "late"})
    model.turns.extend([both, tool(NAME, **CHANGE)])
    await reply(agent)
    proactive, feed, chat, task, after = model.requests
    assert NAME in chat.callable_tools
    for req in (proactive, feed, task, after):
        assert NAME not in names(req) and NAME not in req.callable_tools
        assert HEADING not in str(req.messages)
    assert calls == [({"action": "list"}, True, True)]


@pytest.mark.parametrize(
    "note",
    [
        "已保存，重启伴侣后生效，当前仍按 3 运行",
        "已保存，但没能生效，现在仍按 3 运行",
    ],
)
async def test_prompt_shows_saved_setting_and_pending_runtime_until_restart(dialogue, note):
    agent, model, _ = dialogue
    item = {
        **ITEM,
        "label": "每周小剧场",
        "value": 4,
        "range": {"min": 1, "max": 5},
        "status_note": note,
    }

    async def listing(args, *, owner, private):
        return {"items": [item], "remaining": 1, "recent": []}

    agent.adjust_setting = listing
    await reply(agent)
    item.pop("status_note")
    await reply(agent)
    saved, restarted = (text_parts(r.messages[1].parts) for r in model.requests)
    assert note in saved and note not in restarted
    assert all("每周小剧场" in s and "4" in s for s in (saved, restarted))


@pytest.mark.parametrize(
    "args",
    [
        {**CHANGE, "reason": "x" * 101},
        {**CHANGE, "owner": True},
        {**CHANGE, "private": True},
        {"action": "revert", "number": 1},
        {"action": "list", "reason": "fictional"},
    ],
)
async def test_invalid_arguments_never_reach_service(dialogue, args):
    agent, model, calls = dialogue
    model.turns.append(tool(NAME, **args))
    await reply(agent, scene="public_group")
    assert tool_result(model.requests[-1]) == "invalid_arguments"
    assert not calls


async def test_revert_and_unavailable_do_not_expose_exceptions(dialogue):
    agent, model, calls = dialogue
    revert = {"action": "revert", "number": 107, "asked_by_owner": False, "reason": "fiction"}
    model.turns.append(tool(NAME, **revert))
    await reply(agent)
    assert (revert, True, True) in calls

    async def offline(*args, **kwargs):
        raise RuntimeError(CHANGE["reason"])

    agent.adjust_setting = offline
    model.turns.append(tool(NAME, **CHANGE))
    await reply(agent)
    assert tool_result(model.requests[-1]) == "unavailable"
    assert CHANGE["reason"] not in str(agent.log.entries)
    assert HEADING not in str(model.requests[-1].messages)


async def test_cancelled_model_result_never_audits_adjustment_payload(dialogue):
    agent, model, calls = dialogue
    token = CancelToken()

    async def cancelled(req, cancel):
        token.cancel("test")
        return ModelTurn(usage={}, **tool(NAME, **CHANGE))

    model.turns.append(cancelled)
    with pytest.raises(asyncio.CancelledError):
        await direct(agent, token)
    await asyncio.gather(*tuple(agent.kernel.delivery.background))
    [late] = [r for r in agent.ledger.rows("audit") if r["kind"] == "model.late_result"]
    assert set(late["content"]) == {"finish", "usage"}
    assert CHANGE["reason"] not in str(late)
    assert CHANGE["value"] not in str(late)
    assert not calls


def test_late_reply_after_adjustment_hides_follow_up_text():
    history = ChatMessage(role="assistant", tool_calls=tool(NAME, **CHANGE)["tool_calls"])
    turn = ModelTurn(finish="stop", text=CHANGE["reason"], usage={"input_tokens": 3})
    assert ReplyCall().late_content([history], turn) == {
        "finish": "stop",
        "usage": turn.usage.model_dump(mode="json"),
    }


@pytest.mark.parametrize("post_feed", [False, True], ids=["reply", "owner-feed"])
async def test_late_style_rewrite_protects_only_the_record_with_adjustment(dialogue, post_feed):
    agent, model, calls = dialogue
    channel = enable_feed(agent) if post_feed else None
    reason = CHANGE["reason"]
    draft = f"工具调用 {reason}"
    result = ModelTurn(finish="stop", text=f"改写 {reason}", usage={"input_tokens": 3})

    async def rewrite(req, cancel):
        assert reason in text_parts(req.messages[-1].parts)
        assert not any(msg.tool_calls for msg in req.messages)
        if post_feed:
            assert not req.tools and "动态" in text_parts(req.messages[-2].parts)
        agent.kernel.tokens[req.trace_id].cancel("test")
        return result

    # Identical text in the next record of the same conversation is ordinary content.
    model.turns.append(tool(NAME, **CHANGE))
    for adjusted in (True, False):
        turn = (
            tool("core_post_feed", text=draft) if post_feed else {"finish": "stop", "text": draft}
        )
        model.turns.extend([turn, rewrite])
        trace = await reply(agent)
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        assert agent.ledger.get("record", trace)["exec_status"] == "cancelled"
        audits = [r for r in agent.ledger.rows("audit") if r.get("trace_id") == trace]
        [late] = [r for r in audits if r["kind"] == "model.late_result"]
        assert late["content"] == result.model_dump(
            mode="json", include={"finish", "usage"} if adjusted else None
        )
        usage = [r for r in audits if r["kind"] == "model.usage"]
        assert [(r["purpose"], r["timing"]) for r in usage] == [
            *([("reply", "on_time")] * (2 if adjusted else 1)),
            ("rewrite", "late"),
        ]
        assert usage[-1]["input_tokens"] == 3
        if adjusted:
            assert (CHANGE, True, True) in calls
            assert reason not in str(audits)
    if channel is not None:
        assert not channel.posts and not channel.sent
    assert reason not in str(agent.log.entries)
