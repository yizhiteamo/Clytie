"""B22：通过本体入站和交付路径核对放弃与审计。"""

import pytest

from clytie.agent.policy import text_parts
from clytie.sdk.behavior import Judge, Respond
from clytie.sdk.types import ImagePart, TextPart

from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import event, finish, make_agent
from .test_agent_addressed import facts, group, observe
from .test_agent_asset_groups import asset, asset_agent

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")

GUIDANCE = "看完觉得这次不用说话，就什么都不写，不要写任何表示不回复的标记。"


def audits(agent, kind):
    return [row for row in agent.ledger.rows("audit") if row["kind"] == kind]


def check_decline(agent, trace, kind, reason, judged):
    assert agent.ledger.get("record", trace)["exec_status"] == "ok"
    [row] = audits(agent, "reply.declined")
    assert row == dict(
        kind="reply.declined",
        at=row["at"],
        trace_id=trace,
        conversation_kind=kind,
        reason=reason,
        judged=judged,
    )


@pytest.mark.parametrize("follow_up", ["none", "partner", "others"])
async def test_judged_group_can_decline(tmp_path, monkeypatch, follow_up):
    agent, channel, model = await make_agent(
        tmp_path,
        {"finish": "stop", "text": '{"join":true,"focus":1,"new_topic":false}'},
        {"finish": "stop", "text": ""},
    )

    original = agent.host.behavior

    async def behavior(cid, phase, value, **kwargs):
        if phase == "attention":
            if len(value) == 2:
                kwargs["judge_origin"].append(None)
                return Judge(facts=facts().model_copy(update={"follow_up": follow_up}))
            return Respond(recheck_after=15)
        return await original(cid, phase, value, **kwargs)

    monkeypatch.setattr(agent.host, "behavior", behavior)
    try:
        await agent.receive(group(agent))
        await agent.clock.drain(512)
        await agent.drain()
        judge, reply = model.requests
        assert GUIDANCE not in str(judge.messages)
        assert GUIDANCE in str(reply.messages[1:])
        assert not channel.sent
        [record] = agent.ledger.rows("record")
        check_decline(agent, record["trace_id"], "group", "empty", True)
        assert not audits(agent, "outbound.control_word")
    finally:
        await finish(agent)


@pytest.mark.parametrize("kind", ["private", "group"])
@pytest.mark.parametrize(
    "text",
    [
        "NO_REPLY",
        " no reply\n",
        "No-Response",
        "[NO_REPLY]",
        "【noreply】",
        "（No_Response）",
        "<NOResponse>",
        "(no-reply)",
        "NO RESPONSE",
        "[图片 #2]NO_REPLY",
        "  ",
        "",
    ],
)
async def test_decline_before_reply_hook_and_outbound_check(tmp_path, monkeypatch, kind, text):
    agent, channel, model = await make_agent(tmp_path, {"finish": "stop", "text": text})
    drafts = []
    checks = []
    check = agent.outbound.check

    async def inspect_check(body, *args, **kwargs):
        checks.append(body)
        return await check(body, *args, **kwargs)

    monkeypatch.setattr(agent.outbound, "check", inspect_check)

    def behavior(phase, value):
        if phase == "after_generation":
            drafts.append(text_parts(value.parts))

    observe(agent, monkeypatch, behavior)
    try:
        trace = await agent.receive(group(agent, mention=True) if kind == "group" else event(agent))
        await agent.drain()
        assert GUIDANCE not in str(model.requests[-1].messages)
        assert drafts == [""] and not channel.sent
        assert not any(checks)
        check_decline(agent, trace, kind, "control_word" if text.strip() else "empty", False)
        control = audits(agent, "outbound.control_word")
        if text.strip():
            [row] = control
            assert row == dict(
                kind="outbound.control_word", at=row["at"], trace_id=trace, conversation_kind=kind
            )
        else:
            assert not control
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "text",
    [
        "OK",
        "NO",
        "NO_REPLY 哈哈",
        "我不回了",
        "SKIP",
        "[NO_REPLY)",
        "<NO_RESPONSE>。",
        "[[NO_REPLY]]",
        "我说 NO_REPLY",
    ],
)
async def test_only_whole_control_word_is_filtered(tmp_path, text):
    agent, channel, _ = await make_agent(tmp_path, {"finish": "stop", "text": text})
    try:
        await agent.receive(group(agent, mention=True))
        await agent.drain()
        assert [text_parts(i.parts) for i in channel.sent] == [text]
        assert not audits(agent, "reply.declined") and not audits(agent, "outbound.control_word")
    finally:
        await finish(agent)


@pytest.mark.parametrize("text", ["", "NO_REPLY"])
async def test_group_empty_text_keeps_product(tmp_path, text):
    page = asset(1)
    agent, channel = await asset_agent(tmp_path, {"pages": [page]}, text=text)
    try:
        await agent.receive(event(agent, scene="public_group", mention=True))
        await agent.drain()
        image, card = channel.sent
        assert [p.asset for p in image.parts] == [page]
        assert agent.ledger.rows("record")[0]["task_id"] in text_parts(card.parts)
        assert "NO_REPLY" not in text_parts(card.parts)
        assert not audits(agent, "reply.declined")
        assert len(audits(agent, "outbound.control_word")) == int(bool(text))
    finally:
        await finish(agent)


async def test_proactive_control_word_uses_original_decline(tmp_path):
    agent, channel, _ = await make_agent(tmp_path, {"finish": "stop", "text": "[NO_REPLY]"})
    try:
        submission = await agent.submit("owner_private", topic="虚构话题", reason="test")
        await agent.drain()
        assert not channel.sent
        assert [a["trace_id"] for a in audits(agent, "proactive_declined")] == [submission.trace_id]
        assert len(audits(agent, "outbound.control_word")) == 1
        assert not audits(agent, "reply.declined")
    finally:
        await finish(agent)


async def test_proactive_control_keeps_tool_image(tmp_path):
    page = asset(1)
    agent, channel = await asset_agent(tmp_path, {"pages": [page]}, text="NO_REPLY")
    try:
        await agent.submit("owner_private", topic="虚构插画", reason="test", tools=True)
        await agent.drain()
        [image] = channel.sent
        assert [p.asset for p in image.parts] == [page]
        [control] = audits(agent, "outbound.control_word")
        assert control["conversation_kind"] == "private"
        assert not audits(agent, "proactive_declined")
    finally:
        await finish(agent)


async def test_proactive_direct_media_bypasses_model_and_rejects_text(tmp_path):
    agent, channel, model = await make_agent(tmp_path)
    try:
        part = ImagePart(asset=asset(1))
        await agent.submit("owner_private", parts=[part], reason="test")
        await agent.drain()
        assert [list(i.parts) for i in channel.sent] == [[part]]
        with pytest.raises(ValueError, match="text requires topic mode"):
            await agent.submit("owner_private", parts=[TextPart(text="NO_REPLY")], reason="test")
        assert not model.requests and not audits(agent, "outbound.control_word")
    finally:
        await finish(agent)


async def test_fallback_only_strips_image_placeholders(tmp_path):
    agent, channel, _ = await make_agent(
        tmp_path,
        {"finish": "error", "error": {"code": "model_error", "message": "fictional failure"}},
        changes={"replies": {"fallback_private": "[图片 #1]NO_REPLY"}},
    )
    try:
        await agent.receive(event(agent))
        await agent.drain()
        assert [text_parts(i.parts) for i in channel.sent] == ["NO_REPLY"]
        assert len(audits(agent, "outbound.placeholder_stripped")) == 1
        assert not audits(agent, "outbound.control_word") and not audits(agent, "reply.declined")
    finally:
        await finish(agent)


async def test_reply_rewrite_can_decline_without_fallback(tmp_path):
    agent, channel, model = await make_agent(
        tmp_path,
        {"finish": "stop", "text": "fictional_internal"},
        {"finish": "stop", "text": "NO_RESPONSE"},
    )
    try:
        trace = await agent.receive(group(agent, mention=True))
        await agent.drain()
        assert len(model.requests) == 2 and not channel.sent
        check_decline(agent, trace, "group", "control_word", False)
        assert len(audits(agent, "outbound.control_word")) == 1
    finally:
        await finish(agent)
