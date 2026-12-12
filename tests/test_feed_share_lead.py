"""D1c：分享标记、说明行和受控开场白。"""

import asyncio
from datetime import timedelta

import pytest

from clytie.agent.policy import text_parts
from clytie.clock import SystemClock
from clytie.kernel.feed import FeedIntent
from clytie.plugin_host.support import timed
from clytie.sdk.types import ModelTurn, TextPart

from .test_agent import event
from .test_agent_judgment import FACTS, group, history
from .test_feed_agent import setup_agent as setup_agent
from .test_feed_agent import stop, submit
from .test_prompt_prefix import assert_prefix, ordinary
from .test_task_ack import tool_turn

MARK = "（你把刚发的动态分享到了群里）"


def audits(agent, kind):
    return [r for r in agent.ledger.rows("audit") if r["kind"] == kind]


def check_lead(agent, trace, result, chars):
    [row] = audits(agent, "feed.share.lead")
    assert set(row) == {"kind", "at", "trace_id", "result", "chars"}
    assert (row["trace_id"], row["result"], row["chars"]) == (trace, result, chars)
    assert agent.ledger.get("record", trace)["model_calls"] == 1


async def test_share_marker_in_history_quote_judge_and_task_supplement(setup_agent, monkeypatch):
    agent, channel, model = await setup_agent(
        tool_turn("", "sample"),
        stop("开场"),
        stop("任务完成"),
        stop('{"join":false}'),
        stop("普通答复"),
        stop("再答复"),
    )
    agent.config["feed"].update(share_to=["test_group"], share="all")
    post = FeedIntent(
        intent_id="a" * 32,
        trace_id="b" * 32,
        companion_id=agent.cid,
        channel_id="fake",
        visibility="public",
        parts=[TextPart(text="纸港")],
    )
    tool = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = tool.execute
    monkeypatch.setattr(agent.feed_shares, "_recent", lambda target: False)

    async def work(*args):
        await agent.feed_shares.schedule(post, {}, set())
        await agent.feed_shares.drain()
        return await execute(*args)

    monkeypatch.setattr(tool, "execute", work)
    await ordinary(agent, group(agent, "虚构委托", mention=True))
    share = next(
        i for i in channel.sent if agent.ledger.get("record", i.trace_id).get("feed_share_of")
    )
    assert text_parts(share.parts) == "开场\n\n纸港"
    decorated = MARK + text_parts(share.parts)
    start, lead, continued = model.requests
    assert "虚构委托" not in str(lead.messages)
    assert continued.messages[: len(start.messages)] == start.messages
    assert decorated in text_parts(continued.messages[-1].parts)
    ref = dict(
        channel_id="fake",
        conversation_id="test_group",
        platform_message_id="out-" + share.intent_id,
    )
    incoming = group(agent, "虚构追问", mention=True, reply_to=ref)
    assert await agent.context.quote(incoming.message.reply_to, incoming.conversation) == decorated
    await agent.judgments.decide(incoming.conversation, [incoming], FACTS)
    await ordinary(agent, incoming)
    await ordinary(agent, group(agent, "再问", mention=True))
    judge, first, second = model.requests[3:]
    for request in (judge, first, second):
        assert any(
            m.role == "assistant" and decorated in text_parts(m.parts) for m in request.messages
        )
        assert any(
            m.role == "user" and "引用：" + decorated in text_parts(m.parts)
            for m in request.messages
        )
        assert (
            sum(text_parts(m.parts).count(MARK) for m in request.messages if m.role == "assistant")
            == 1
        )
    assert_prefix(first, second)
    model.turns.append(stop("普通主动消息"))
    await agent.submit("test_group", topic="虚构话题", reason="fixture")
    await agent.drain()
    messages = await agent.context.build(incoming.conversation, None, [], "")
    lines = [text_parts(m.parts) for m in messages if m.role == "assistant"]
    assert any("普通主动消息" in line for line in lines)
    assert sum(line.count(MARK) for line in lines) == 1


@pytest.mark.parametrize("mode,qualifier", [("comics", "带漫画的"), ("all", "")])
async def test_share_explanation_by_scene_and_proactive_budget(setup_agent, mode, qualifier):
    agent, _, model = await setup_agent()
    agent.config["feed"]["max_chars"] = 100
    for _ in range(5):
        model.turns.append(stop("虚构纸港" * 15))
        await submit(agent)
        await agent.drain()
    agent.config["feed"]["visibility"] = "self"
    model.turns.append(stop("虚构秘密"))
    await submit(agent)
    await agent.drain()

    async def summary(item, proactive=False):
        messages = await agent.context.build(
            item.conversation,
            None if proactive else item.message.sender,
            [],
            "",
            proactive=proactive,
        )
        return next(
            (text_parts(m.parts) for m in messages if text_parts(m.parts).startswith("最近的动态")),
            "",
        )

    target, owner = group(agent, ""), event(agent)
    assert "分享到" not in await summary(owner)
    assert "分享到" not in await summary(target)
    agent.config["feed"].update(share=mode, share_to=["test_group"])
    line = f"你发的{qualifier}动态会同时分享到"
    assert (await summary(target)).splitlines()[1] == line + "这个群"
    assert "分享到" not in await summary(group(agent, "", cid="other_group"))
    assert "分享到" not in await summary(event(agent, role="stranger", scene="stranger_private"))
    for proactive in [False, True]:
        block = await summary(owner, proactive)
        assert block.splitlines()[1] == line + "主人指定的群"
        assert "test_group" not in block and len(block) <= 400
        assert ("虚构秘密" in block) == (not proactive)
        assert "#5 " in block
        if proactive:
            assert len(block) == 400


async def test_share_skips_after_waiting_for_group_lock(setup_agent):
    agent, channel, model = await setup_agent(stop("纸灯"))
    agent.config["feed"].update(share="all", share_to=["test_group"])
    queued = asyncio.Event()

    class GroupLock(asyncio.Lock):
        async def acquire(self):
            queued.set()
            return await super().acquire()

    lock = agent.feed_shares.group_locks["test_group"] = GroupLock()
    async with lock:
        queued.clear()
        await submit(agent)
        await timed(queued.wait(), SystemClock(), 5)
        await agent.proactive_pause.set(True)
    await agent.drain()
    assert len(model.requests) == 1 and not channel.sent
    assert not audits(agent, "feed.share.lead")
    assert [r["reason"] for r in audits(agent, "feed.share.skipped")] == ["paused"]


async def test_share_lead_controlled_request_and_usage(setup_agent):
    async def lead(request, token):
        assert request.budget.deadline == agent.clock.now() + timedelta(seconds=20)
        return ModelTurn(
            finish="stop", text="  " + "星" * 30 + " [图片 #2] ", usage={"input_tokens": 42}
        )

    agent, channel, model = await setup_agent(stop("纸灯"), lead)
    agent.config["feed"].update(share="all", share_to=["test_group"])
    history(agent, group(agent, "不带这条虚构聊天"))
    agent.clock.advance(121)
    await submit(agent)
    await agent.drain()
    assert channel.posts == [("纸灯", [], "public")]
    [intent] = channel.sent
    assert text_parts(intent.parts) == "星" * 30 + "\n\n纸灯"
    _, request = model.requests
    assert request.trace_id == intent.trace_id and not request.tools and not request.callable_tools
    assert request.budget.max_tool_rounds == 0
    assert all(p.type == "text" for m in request.messages for p in m.parts)
    prompt = "\n".join(text_parts(m.parts) for m in request.messages)
    assert all(s in prompt for s in ("Fictional persona", "纸灯", "0 张图", "30", "群"))
    assert all(
        s not in prompt for s in ("不带这条虚构聊天", "fictional private detail", "最近的动态")
    )
    check_lead(agent, intent.trace_id, "used", 30)
    [usage] = [r for r in audits(agent, "model.usage") if r["trace_id"] == intent.trace_id]
    assert (usage["purpose"], usage["timing"], usage["input_tokens"]) == (
        "feed_share_lead",
        "on_time",
        42,
    )


@pytest.mark.parametrize(
    "value,result,chars",
    [
        (" [图片 #5] ", "empty", 0),
        ("【NO_REPLY】", "empty", 0),
        ("灯" * 31, "too_long", 31),
        ("fictional_internal", "blocked", 18),
        ("虚构禁语", "blocked", 4),
        ({"finish": "error"}, "error", 0),
        ({"finish": "deadline"}, "timeout", 0),
        (tool_turn("不能用", "sample"), "error", 0),
        (None, "error", 0),
    ],
)
async def test_share_lead_fallback_and_safe_audit(setup_agent, value, result, chars):
    async def failed(req, token):
        raise RuntimeError("虚构异常")

    turn = stop(value) if isinstance(value, str) else value or failed
    agent, channel, model = await setup_agent(
        stop("纸灯"), turn, outbound={"style_words": ["虚构禁语"]}
    )
    agent.config["feed"].update(share="all", share_to=["test_group"])
    await submit(agent)
    await agent.drain()
    assert len(model.requests) == 2
    [intent] = channel.sent
    assert text_parts(intent.parts) == "纸灯"
    check_lead(agent, intent.trace_id, result, chars)
    if value == "【NO_REPLY】":
        [row] = [r for r in agent.ledger.rows("audit") if r["kind"] == "outbound.control_word"]
        assert row["conversation_kind"] == "group"


@pytest.mark.parametrize("outcome", ["timeout", "silenced", "shutdown_before_send", "owner_absent"])
async def test_share_lead_deadline_and_delivery_recheck(setup_agent, monkeypatch, outcome):
    started, release = asyncio.Event(), asyncio.Event()
    present = True

    async def lead(req, token):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            assert token.cancelled
            await release.wait()
        return ModelTurn(finish="stop", text="虚构迟到内容", usage={"output_tokens": 7})

    agent, channel, model = await setup_agent(stop("纸灯"), lead)
    agent.config["feed"].update(share="all", share_to=["test_group"])
    if outcome == "owner_absent":
        agent.admission.mode = "owner_present"
        features = channel.features().model_copy(update={"supports_membership": True})
        monkeypatch.setattr(channel, "features", lambda: features)

        async def member(cid, actor):
            return present

        monkeypatch.setattr(channel, "is_member", member, raising=False)
    try:
        await submit(agent)
        await timed(started.wait(), SystemClock(), 5)
        trace = model.requests[-1].trace_id
        if outcome == "timeout":
            await agent.clock.advance_and_drain(19)
            assert not channel.sent
            agent.clock.advance(1)
        elif outcome == "silenced":
            agent.kernel.delivery.silenced = True
        elif outcome == "shutdown_before_send":
            agent.shutting_down = True
            agent.feed_shares.stopping.set()
        else:
            present = False
            release.set()
        await timed(asyncio.shield(agent.drain()), SystemClock(), 5)
        assert len(model.requests) == 2
        if outcome == "timeout":
            [intent] = channel.sent
            assert text_parts(intent.parts) == "纸灯"
            check_lead(agent, trace, "timeout", 0)
        else:
            assert not channel.sent
            assert [r["reason"] for r in audits(agent, "feed.share.skipped")] == [outcome]
    finally:
        release.set()
    while agent.kernel.delivery.background:
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
    [usage] = [r for r in audits(agent, "model.usage") if r["trace_id"] == trace]
    assert usage["purpose"] == "feed_share_lead" and usage["output_tokens"] == 7
    assert usage["timing"] == ("on_time" if outcome == "owner_absent" else "late")
    assert not audits(agent, "model.late_result")
    assert "虚构迟到内容" not in str(agent.ledger.rows("audit"))
