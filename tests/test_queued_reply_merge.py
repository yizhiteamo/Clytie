"""B18 §7. Exercise both the attention window and the wait for a chat slot."""

import asyncio

import pytest

from clytie.agent.policy import text_parts
from clytie.sdk.types import ModelTurn

from .host_helpers import enable
from .test_agent import event, finish, make_agent
from .test_agent_judgment import group
from .test_agent_model_usage import usages
from .test_agent_prewrite import discarded, draft, prompt


async def close_window(agent, item):
    key = (item.conversation.conversation_id, item.message.sender.actor_id)
    timer = agent.batches[key]["timer"]
    await agent.clock.advance_and_drain(3)
    await timer


async def test_open_batch_then_queued_record_merge_all_three_into_one_reply(tmp_path):
    writing, release = asyncio.Event(), asyncio.Event()

    async def first(request, token):
        writing.set()
        await release.wait()
        return ModelTurn(text="fictional original reply", finish="stop", usage={})

    agent, channel, model = await make_agent(tmp_path, first)
    try:
        original = await agent.receive(event(agent, "original question"))
        await writing.wait()
        await enable(agent.host, "chat-timing")
        items = [event(agent, f"fictional addition {i}") for i in range(3)]
        for item in items[:2]:
            await agent.receive(item)
        await close_window(agent, items[1])
        (queued,) = [r for r in agent.ledger.rows("record") if r["exec_status"] == "pending"]
        await agent.receive(items[2])
        await close_window(agent, items[2])
        assert len(agent.ledger.rows("record")) == 2
        assert all(
            agent.ledger.get("inbound", item.event_id)["merged_into"] == queued["trace_id"]
            for item in items
        )
        assert not channel.sent and agent.ledger.get("record", original)["exec_status"] == "running"
        release.set()
        await agent.drain()
        assert len(channel.sent) == len(model.requests) == 2
        assert text_parts(channel.sent[0].parts) == "fictional original reply"
        assert all(f"fictional addition {i}" in prompt(model.requests[-1]) for i in range(3))
    finally:
        release.set()
        await finish(agent)


async def test_group_only_absorbs_approved_messages_from_same_speaker(tmp_path):
    writing, release = asyncio.Event(), asyncio.Event()

    async def first(request, token):
        writing.set()
        await release.wait()
        return ModelTurn(text="fictional reply", finish="stop", usage={})

    agent, channel, _ = await make_agent(tmp_path, first)
    try:
        await agent.receive(group(agent, "already writing", mention=True))
        await writing.wait()
        candidate = await agent.receive(group(agent, "next question", mention=True))
        other = await agent.receive(group(agent, "another speaker", mention=True, actor="peer"))
        assert candidate != other
        extra = group(agent, "more detail", mention=True)
        assert await agent.receive(extra) == candidate
        ignored = group(agent, "skip this")
        assert await agent.receive(ignored) is None
        row = agent.ledger.get("inbound", ignored.event_id)
        assert row["state"] == "ignored" and row.get("merged_into") is None
        release.set()
        await agent.drain()
        assert len(channel.sent) == 3
    finally:
        release.set()
        await finish(agent)


@pytest.mark.parametrize("quote", [False, True])
async def test_cancel_can_still_select_the_queued_reply_after_absorption(tmp_path, quote):
    writing, release = asyncio.Event(), asyncio.Event()

    async def first(request, token):
        writing.set()
        await release.wait()
        return ModelTurn(text="fictional original reply", finish="stop", usage={})

    agent, _, model = await make_agent(tmp_path, first)
    try:
        await agent.receive(event(agent, "currently writing"))
        await writing.wait()
        trace = await agent.receive(event(agent, "queued request"))
        absorbed = event(agent, "more details")
        assert await agent.receive(absorbed) == trace
        cancel = event(agent, "停", reply_to=absorbed.message.ref if quote else None)
        response = await agent.receive(cancel)
        assert agent.ledger.get("record", trace)["exec_status"] == "cancelled"
        assert response != trace
        release.set()
        await agent.drain()
        assert len(model.requests) == 2 and "取消结果：cancelled" in prompt(model.requests[-1])
    finally:
        release.set()
        await finish(agent)


async def test_absorbed_message_discards_queued_prewrite_before_its_context_is_used(tmp_path):
    writing, release = asyncio.Event(), asyncio.Event()

    async def first(request, token):
        writing.set()
        await release.wait()
        return ModelTurn(text="fictional occupying reply", finish="stop", usage={})

    async def prepare(request, token):
        return ModelTurn(text="obsolete draft", finish="stop", usage={"output_tokens": 3})

    async def revised(request, token):
        return ModelTurn(text="fictional revised reply", finish="stop", usage={"output_tokens": 7})

    agent, channel, model = await make_agent(
        tmp_path,
        first,
        prepare,
        revised,
        changes={"agent": {"max_concurrent_chats": 1}, "tasks": {"max_concurrent": 1}},
    )
    try:
        await agent.receive(event(agent, "occupy the slot"))
        await writing.wait()
        await enable(agent.host, "chat-timing")
        first_item = group(agent, "original group question", mention=True)
        await agent.receive(first_item)
        prepared = draft(agent, first_item)
        await prepared.task
        await close_window(agent, first_item)
        trace = prepared.trace
        assert agent.ledger.get("record", trace)["exec_status"] == "pending"
        second_item = group(agent, "additional group detail", mention=True)
        await agent.receive(second_item)
        await close_window(agent, second_item)
        (drop,) = discarded(agent)
        assert drop["trace_id"] == trace and drop["reason"] == "merged_rewrite"
        assert set(drop) == {"kind", "at", "trace_id", "conversation_id", "reason"}
        assert all(
            agent.ledger.get("inbound", item.event_id)["merged_into"] == trace
            for item in (first_item, second_item)
        )
        release.set()
        await agent.drain()
        assert len(channel.sent) == 2
        assert "obsolete draft" not in [text_parts(i.parts) for i in channel.sent]
        assert "additional group detail" in prompt(model.requests[-1])
        (record,) = [r for r in agent.ledger.rows("record") if r["conversation_id"] == "test_group"]
        assert record["trace_id"] == trace and record["model_calls"] == 2
        assert [
            (u["prepared"], u["output_tokens"]) for u in usages(agent) if u["trace_id"] == trace
        ] == [(True, 3), (False, 7)]
    finally:
        release.set()
        await finish(agent)
