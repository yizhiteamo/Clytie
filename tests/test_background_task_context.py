"""B18 §10.4–6：进行中的委托、聊天补充和群聊引用。"""

from dataclasses import replace
from datetime import timedelta

import pytest

from clytie.agent.policy import text_parts
from clytie.config import thaw
from clytie.sdk.types import ImagePart, Receipt, TextPart

from .host_helpers import enable
from .test_agent import event, finish, make_agent
from .test_agent_asset_groups import asset
from .test_agent_judgment import group, history
from .test_agent_placeholders import with_parts
from .test_agent_reply_references import capture_drafts
from .test_task_ack import tool_turn

HEADING = "你做这件事期间，会话里又聊了这些："


async def test_current_tasks_only_in_turn_state_with_ability_requester_and_queue(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    current = event(agent)
    owner = current.message.sender
    # The legacy echo tool gets its display name from the plugin manifest.

    async def build():
        return await agent.context.build(
            current.conversation, owner, [current], "状态", main_reply=True
        )

    try:
        before = await build()
        assert all("进行中的委托" not in text_parts(m.parts) for m in before)
        for i in (6, 7, *reversed(range(6))):
            request = event(agent, cid="test_group" if i == 6 else "owner_private")
            agent.ledger.claim_inbound(request)
            task = agent.ledger.open_record(event_id=request.event_id)
            when = (agent.clock.now() - timedelta(minutes=10 - i)).isoformat()
            task.update(
                kind="task",
                tool="echo",
                task_id=f"{i:08x}",
                exec_status="ok" if i == 7 else "running",
                claimed_at=when,
                slot_acquired_at=when if i != 1 else None,
                deadline=when if i != 1 else None,
            )
            with agent.ledger.transaction():
                agent.ledger.put("record", task["trace_id"], task)
            if i == 6:
                # A live task elsewhere must not change a single byte of this request.
                assert [m.model_dump_json() for m in await build()] == [
                    m.model_dump_json() for m in before
                ]
        after = await build()
        (state,) = [text_parts(m.parts) for m in after if "进行中的委托" in text_parts(m.parts)]
        assert state.splitlines()[0] == "进行中的委托"
        lines = state.splitlines()[1:]
        assert len(lines) == 6
        assert lines[-1] == "另有 1 条"
        for i, line in enumerate(lines[:5]):
            assert f"{i:08x}" in line and "echo-tool" in line and "owner" in line
            assert ("排队中" if i == 1 else f"{10 - i} 分钟") in line
        assert after[0] == before[0]
    finally:
        await finish(agent)


@pytest.mark.parametrize("interrupt", [False, True])
async def test_background_focus_is_original_even_with_model_marker(tmp_path, interrupt):
    agent, channel, model = await make_agent(
        tmp_path, tool_turn(""), {"finish": "stop", "text": "[回复 #1]示例结果"}
    )
    await enable(agent.host, "reply-form")
    seen = capture_drafts(agent)
    history(agent, group(agent, "早先的话"))
    original = group(agent, "请回显示例", mention=True)
    tool = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = tool.execute

    async def work(*args):
        if interrupt:
            history(agent, group(agent, "插话的示例", actor="peer"))
        return await execute(*args)

    tool.execute = work
    try:
        await agent.receive(original)
        await agent.drain()
        assert seen[-1].focus == original.message.ref
        assert channel.sent[-1].target == (original.message.ref if interrupt else None)
        assert (
            model.requests[-1].messages[: len(model.requests[0].messages)]
            == model.requests[0].messages
        )
        tail = model.requests[-1].messages[len(model.requests[0].messages) :]
        assert [m.role for m in tail] == (
            ["assistant", "tool", "system", "user"] if interrupt else ["assistant", "tool"]
        )
        if interrupt:
            assert text_parts(tail[-2].parts) == HEADING
            assert text_parts(tail[-1].parts).startswith("[#3] ")
    finally:
        await finish(agent)


@pytest.mark.parametrize("long", [False, True])
async def test_background_new_lines_once_bounded_and_visible(tmp_path, long):
    agent, _, model = await make_agent(
        tmp_path,
        tool_turn("", "a"),
        tool_turn("", "b", {"text": "sample two"}),
        {"finish": "stop", "text": "完成"},
    )
    tool = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = tool.execute
    private = event(agent, "其他会话的虚构内容")
    counter = 0

    async def work(*args):
        nonlocal counter
        counter += 1
        if counter == 1:
            history(agent, private)
            history(agent, group(agent, "暂停时的虚构内容"), reason="boundary_paused")
            for i in range(24):
                history(
                    agent,
                    group(
                        agent,
                        f"sample-{i:02}/" + ("长" * 200 if long else ""),
                        reply_to=private.message.ref if i == 23 else None,
                    ),
                )
        else:
            history(agent, group(agent, "第二回合的新话"))
        return await execute(*args)

    tool.execute = work
    try:
        await agent.receive(group(agent, "请回显两次", mention=True))
        await agent.drain()
        assert len(model.requests) == 3
        first, second, final = (r.messages for r in model.requests)
        extra = second[len(first) + 2 :]
        assert extra[0].role == "system"
        assert text_parts(extra[0].parts) == HEADING + "\n更早的省略了"
        rows = [text_parts(m.parts) for m in extra[1:]]
        assert len(rows) <= 20 and sum(map(len, rows)) <= 2000
        assert all(m.role == "user" for m in extra[1:])
        assert "sample-23/" in rows[-1] and "引用了一条看不到的消息" in rows[-1]
        assert all("sample-00/" not in row and "虚构内容" not in row for row in rows)
        assert final[: len(second)] == second
        final_tail = final[len(second) :]
        assert [m.role for m in final_tail] == ["assistant", "tool", "system", "user"]
        assert text_parts(final_tail[-2].parts) == HEADING
        assert "第二回合的新话" in text_parts(final_tail[-1].parts)
    finally:
        await finish(agent)


async def test_background_late_receipt_and_newly_visible_message(tmp_path):
    agent, _, model = await make_agent(
        tmp_path,
        tool_turn("", "a"),
        tool_turn("", "b", {"text": "second"}),
        {"finish": "stop", "text": "完成"},
    )
    old = event(agent, "早已收到的请求")
    agent.ledger.claim_inbound(old)
    record = agent.ledger.open_record(event_id=old.event_id)
    intent = agent.intent(record, [TextPart(text="其他记录的虚构回复")])
    agent.ledger.seal(record["trace_id"], "ok", [intent])
    attempt = agent.ledger.begin_attempt(intent.intent_id)
    delayed = event(agent, "稍后准入的示例")
    tool = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = tool.execute
    calls = 0

    async def work(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            agent.ledger.claim_inbound(delayed)
            agent.ledger.record_receipt(
                intent.intent_id,
                attempt,
                Receipt(
                    intent_id=intent.intent_id,
                    status="sent",
                    at=agent.clock.now(),
                    platform_message_id="fictional-late-receipt",
                ),
            )
            agent.clock.advance(1)
            history(agent, event(agent, "刚收到的虚构消息"))
        else:
            agent.ledger.ignore(delayed.event_id, "skipped")
        return await execute(*args)

    tool.execute = work
    try:
        await agent.receive(event(agent, "请回显"))
        await agent.drain()
        first, second, last = (r.messages for r in model.requests)
        late = second[len(first) + 2 :]
        assert [(m.role, text_parts(m.parts)) for m in late] == [
            ("system", HEADING),
            ("assistant", "其他记录的虚构回复"),
            ("user", "owner owner（昵称：）：刚收到的虚构消息"),
        ]
        assert last[: len(second)] == second
        late = last[len(second) + 2 :]
        assert [(m.role, text_parts(m.parts)) for m in late] == [
            ("system", HEADING),
            ("user", "owner owner（昵称：）：稍后准入的示例"),
        ]
    finally:
        await finish(agent)


async def test_private_task_name_follows_group_speaker_and_cancellation_rights(tmp_path):
    agent, _, _ = await make_agent(tmp_path, changes={"permissions": {"owner": ["*"]}})
    manifest = agent.host.manifests["echo-tool"]
    data = thaw(manifest.data)
    name = "虚构私人能力"
    data["contributes"]["tools"][0]["ability"] = {"name": name, "text": "虚构说明"}
    agent.host.manifests["echo-tool"] = replace(manifest, data=data)
    original = event(agent, "原请求", scene="public_group")
    agent.ledger.claim_inbound(original)
    record = agent.ledger.open_record(event_id=original.event_id)
    task_id = "abcde012"
    record.update(
        kind="task",
        tool="echo",
        task_id=task_id,
        exec_status="running",
        claimed_at=agent.ledger.now(),
    )
    with agent.ledger.transaction():
        agent.ledger.put("record", record["trace_id"], record)
        agent.ledger.put(
            "invocation",
            "sample",
            {
                "trace_id": record["trace_id"],
                "tool": "echo",
                "status": "running",
                "plan": {"summary": name},
                "result": {"content": name},
            },
        )
    try:
        for role in ("owner", "member"):
            current = event(agent, "现在怎样", scene="public_group", role=role)
            actor = current.message.sender
            _, states = await agent.tools(current.conversation, actor)
            messages = await agent.context.build(
                current.conversation, actor, [current], states, main_reply=True
            )
            all_lines = [text_parts(m.parts) for m in messages]
            (status,) = [s for s in all_lines if s.startswith("进行中的委托")]
            assert f"{task_id} · {name if role == 'owner' else '委托'} · owner" in status
            assert "排队中" in status
            if role == "member":
                assert all(name not in s and "echo" not in s for s in all_lines)
                assert (
                    await agent.kernel.cancel(agent.cid, actor, "test_group", task_id=task_id)
                    == "denied"
                )
                assert not agent.ledger.get("record", record["trace_id"])["cancelled"]
    finally:
        await finish(agent)


async def test_background_image_placeholder_survives_view_in_next_tool_round(tmp_path):
    view = {
        "finish": "tool_calls",
        "tool_calls": [
            {"tool": "core_view_image", "call_id": "view", "arguments": {"numbers": [1]}}
        ],
    }
    agent, _, model = await make_agent(
        tmp_path, tool_turn(""), view, {"finish": "stop", "text": "完成"}
    )
    agent.features = agent.features.model_copy(update={"supports_images": True})
    image = asset(1)
    incoming = with_parts(event(agent), [TextPart(text="看这个示例"), ImagePart(raw_ref="sample")])
    tool = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = tool.execute

    async def work(*args):
        history(agent, incoming)
        agent.ledger.update_media(incoming.event_id, 1, "ok", image)
        return await execute(*args)

    tool.execute = work
    try:
        await agent.receive(event(agent))
        await agent.drain()
        first, second, last = (r.messages for r in model.requests)
        assert second[: len(first)] == first
        line = second[-1]
        assert line.role == "user" and "[图片 #1，未附上，可用 core_view_image 查看]" in text_parts(
            line.parts
        )
        assert last.count(line) == 1
        assert [(m.role, p.asset) for m in last for p in m.parts if p.type == "image"] == [
            ("user", image)
        ]
    finally:
        await finish(agent)
