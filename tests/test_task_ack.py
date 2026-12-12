"""B15 §7.3：脚本模型、临时账本和假平台验证开始任务时的回复。"""

import json

import pytest

from clytie.agent.policy import text_parts
from clytie.sdk.types import Denial, Receipt, TextPart

from .host_helpers import ROOT, enable, plugin
from .test_agent import event, finish, make_agent
from .test_agent_asset_groups import asset

ACK = "我来画，稍等一会儿。"
FINAL = {"finish": "stop", "text": "已经画好了。"}


def tool_turn(text=ACK, call_id="first", arguments=None):
    return {
        "finish": "tool_calls",
        "text": text,
        "tool_calls": [
            {
                "call_id": call_id,
                "tool": "echo",
                "arguments": {"text": "sample"} if arguments is None else arguments,
            }
        ],
    }


def declare_heavy_echo(agent):
    declarations = agent.declarations

    def with_heavy_tool():
        values = declarations()
        pid, declaration = values["echo"]
        values["echo"] = (pid, {**declaration, "heavy": True})
        return values

    agent.declarations = with_heavy_tool


async def setup(tmp_path, *turns, visible=False, heavy=True):
    agent, channel, model = await make_agent(
        tmp_path,
        *turns,
        FINAL,
        changes={"task_reactions": {"enabled": visible, "min_interval_seconds": 0}},
    )
    if heavy:
        declare_heavy_echo(agent)
    return agent, channel, model


def assistant_texts(request):
    return [text_parts(m.parts) for m in request.messages if m.role == "assistant" and m.tool_calls]


def ack_audit(agent, trace):
    rows = [
        r for r in agent.ledger.rows("audit") if r["kind"] == "task.ack" and r["trace_id"] == trace
    ]
    for r in rows:
        fields = {"kind", "at", "trace_id", "reason"}
        if r["reason"] == "sent":
            fields.add("intent_ids")
            assert r["intent_ids"] and all(
                agent.ledger.get("intent", i)["trace_id"] == trace for i in r["intent_ids"]
            )
        assert set(r) == fields
    return [r["reason"] for r in rows]


async def test_heavy_ack_uses_reply_pipeline_before_execute_and_final_assets(tmp_path):
    agent, channel, model = await setup(tmp_path, tool_turn())
    stages = []
    behavior = agent.host.behavior

    async def observe(cid, phase, value, **kwargs):
        if phase in {"after_generation", "before_send"}:
            stages.append(phase)
        return await behavior(cid, phase, value, **kwargs)

    agent.host.behavior = observe
    capability = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = capability.execute
    page = asset(1)

    async def draw(plan, invocation, cancel):
        stages.append("execute")
        assert invocation.task_id
        assert [text_parts(i.parts) for i in channel.sent] == [ACK]
        result = await execute(plan, invocation, cancel)
        return result.model_copy(update={"assets": [page]})

    capability.execute = draw
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert stages == [
            "after_generation",
            "before_send",
            "execute",
            "after_generation",
            "before_send",
        ]
        first, final, image = channel.sent
        assert first.kind == "reply" and text_parts(first.parts) == ACK
        assert final.task_id in text_parts(final.parts) and FINAL["text"] in text_parts(final.parts)
        assert image.parts[0].asset == page
        assert assistant_texts(model.requests[-1]) == [ACK]
        assert ack_audit(agent, trace) == ["sent"]
        assert agent.ledger.get("intent", first.intent_id)["status"] == "sent"
        await agent.receive(event(agent, "下一件事"))
        await agent.drain()
        assert any(ACK in text_parts(m.parts) for m in model.requests[-1].messages)
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("denied", "not_accepted"),
        ("invalid", "not_accepted"),
        ("prepare", "not_accepted"),
        ("blocked", "outbound_blocked"),
        ("empty", "no_text"),
        ("control", "no_text"),
    ],
)
async def test_unsent_ack_clears_only_assistant_text(tmp_path, mode, reason):
    text = {"blocked": "tool_call", "empty": "", "control": "NO_REPLY"}.get(mode, ACK)
    agent, channel, model = await setup(
        tmp_path, tool_turn(text, arguments={} if mode == "invalid" else None)
    )
    if mode == "denied":
        agent.config["permissions"]["owner"] = []
    if mode == "prepare":

        async def deny(call, invocation):
            return Denial(reason_code="unavailable", message_for_model="暂不可用")

        agent.host.registrations(agent.cid, "tool")[0].implementation.prepare = deny
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert len(model.requests) == 2
        assert assistant_texts(model.requests[-1]) == [""]
        assert len(channel.sent) == 1 and FINAL["text"] in text_parts(channel.sent[0].parts)
        assert ack_audit(agent, trace) == [reason]
        if mode == "control":
            kinds = [r["kind"] for r in agent.ledger.rows("audit")]
            assert kinds.count("outbound.control_word") == 1 and "reply.declined" not in kinds
    finally:
        await finish(agent)


@pytest.mark.parametrize("ack", ["[图片 #1]" + ACK, "[图片 #1]"])
async def test_ack_strips_image_placeholder(tmp_path, ack):
    agent, channel, model = await setup(tmp_path, tool_turn(ack))
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        sent = ack.endswith(ACK)
        assert ack_audit(agent, trace) == (["sent"] if sent else ["no_text"])
        assert [text_parts(i.parts) for i in channel.sent[:-1]] == ([ACK] if sent else [])
        assert assistant_texts(model.requests[-1]) == ([ACK] if sent else [""])
        assert [
            r["count"]
            for r in agent.ledger.rows("audit")
            if r["kind"] == "outbound.placeholder_stripped"
        ] == [1]
    finally:
        await finish(agent)


async def test_multiple_heavy_rounds_emit_one_ack(tmp_path):
    agent, channel, model = await setup(tmp_path, tool_turn(), tool_turn("我接着画。", "second"))
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert assistant_texts(model.requests[-1]) == [ACK, ""]
        assert len(channel.sent) == 2
        assert ack_audit(agent, trace) == ["sent"]
    finally:
        await finish(agent)


async def test_first_accepted_heavy_in_record_after_rejection(tmp_path):
    agent, channel, model = await setup(
        tmp_path, tool_turn(arguments={}), tool_turn("我来处理。", "second")
    )
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert assistant_texts(model.requests[-1]) == ["", "我来处理。"]
        assert [text_parts(i.parts) for i in channel.sent[:-1]] == ["我来处理。"]
        assert ack_audit(agent, trace) == ["sent"]
    finally:
        await finish(agent)


@pytest.mark.parametrize("light", [True, False])
async def test_heavy_after_another_tool_in_same_turn(tmp_path, light):
    sample = ROOT / "plugins" / "echo-tool"
    declaration = json.loads((sample / "plugin.json").read_bytes())["contributes"]["tools"][0]
    plugin(
        tmp_path,
        "other-tool",
        (sample / "plugin.py").read_text(encoding="utf-8"),
        contributes={"tools": [dict(declaration, name="other_echo", light=light)]},
    )
    turn = tool_turn()
    turn["tool_calls"].insert(
        0, {"tool": "other_echo", "call_id": "earlier", "arguments": {"text": "sample"}}
    )
    agent, channel, model = await setup(tmp_path, turn)
    agent.config["plugins"]["other-tool"] = {"enabled": True}
    await enable(agent.host, "other-tool")
    events = []
    for reg in agent.host.registrations(agent.cid, "tool"):

        def observe(execute, name):
            async def call(plan, invocation, cancel):
                events.append((name, len(channel.sent)))
                return await execute(plan, invocation, cancel)

            return call

        reg.implementation.execute = observe(reg.implementation.execute, reg.key)
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert events == [("other_echo", 0), ("echo", 1)]
        assert ack_audit(agent, trace) == ["sent"]
        assert assistant_texts(model.requests[-1]) == [ACK]
    finally:
        await finish(agent)


@pytest.mark.parametrize("status", ["failed", "unknown"])
async def test_split_ack_receipt_never_repeats_or_relabels_ack(tmp_path, status):
    text = "我来画。稍等。还有一句。"
    agent, channel, _ = await setup(tmp_path, tool_turn(text), tool_turn(ACK, "second"))
    behavior = agent.host.behavior
    send = channel.send

    async def split(cid, phase, value, **kwargs):
        if phase == "after_generation" and text_parts(value.parts) == text:
            return value.model_copy(
                update={
                    "form": "split",
                    "parts": [TextPart(text=p) for p in ("我来画。", "稍等。", "还有一句。")],
                }
            )
        return await behavior(cid, phase, value, **kwargs)

    async def send_with_failure(intent, cancel):
        if text_parts(intent.parts) == "稍等。":
            channel.sent.append(intent)
            return Receipt(
                intent_id=intent.intent_id,
                at=agent.clock.now(),
                status=status,
                error={"code": "transient", "message": ""} if status == "failed" else None,
            )
        return await send(intent, cancel)

    agent.host.behavior = split
    channel.send = send_with_failure
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert ack_audit(agent, trace) == ["sent"]
        (row,) = [r for r in agent.ledger.rows("audit") if r["kind"] == "task.ack"]
        first, second, third = [agent.ledger.get("intent", i) for i in row["intent_ids"]]
        assert [i["status"] for i in (first, second, third)] == ["sent", status, "failed"]
        assert [i["attempts"] for i in (first, second, third)] == [1, 1, 0]
        assert [text_parts(i.parts) for i in channel.sent[:-1]] == ["我来画。", "稍等。"]
        assert FINAL["text"] in text_parts(channel.sent[-1].parts)
    finally:
        await finish(agent)


@pytest.mark.parametrize("visible,heavy", [(True, True), (False, False)])
async def test_visible_reactions_or_nonheavy_preserve_tool_round_behavior(tmp_path, visible, heavy):
    agent, channel, model = await setup(tmp_path, tool_turn(), visible=visible, heavy=heavy)
    try:
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert len(channel.sent) == 1
        assert bool(channel.reacts) == visible
        assert assistant_texts(model.requests[-1]) == [ACK]
        assert not ack_audit(agent, trace)
    finally:
        await finish(agent)
