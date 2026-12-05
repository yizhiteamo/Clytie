"""B18 对话与委托名额通过真实提交入口交接。"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from clytie.kernel.ledger import Ledger
from clytie.sdk.types import ToolResult
from clytie.supervisor.companion import Companion

from .host_helpers import enable
from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_agent_asset_groups import asset
from .test_feed_agent import stop
from .test_memory_agent import tool
from .test_task_ack import ACK, declare_heavy_echo, tool_turn


def test_newly_accepted_task_has_no_deadline_before_slot_grant(tmp_path):
    from .test_kernel_reactions import fixture

    ledger, _, _, _, trace = fixture(tmp_path)
    try:
        assert ledger.get("record", trace)["deadline"] is None
        assert ledger.health_counts()["tasks"] == {"running": 0, "queued": 1}
    finally:
        ledger.close()


def hold_capability(agent, monkeypatch, name="echo"):
    capability = next(
        r.implementation for r in agent.host.registrations(agent.cid, "tool") if r.key == name
    )
    gates = {}
    release_all = asyncio.Event()

    async def draw(plan, invocation, cancel):
        gate = gates[invocation.trace_id] = asyncio.Event()
        waits = [asyncio.create_task(signal.wait()) for signal in (gate, release_all, cancel)]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            cancel.raise_if_cancelled()
        finally:
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
        return ToolResult(call_id="draw", status="ok", content="画好了", data={}, assets=[asset(1)])

    monkeypatch.setattr(capability, "execute", draw)
    return gates, release_all


async def settled(agent):
    await agent.clock.drain(600)


async def test_two_background_tasks_allow_private_and_group_replies_and_finish_with_products(
    tmp_path, monkeypatch
):
    panel = {"scene": "纸船", "characters": [], "dialogue": []}
    comic = tool("draw_comic", title="纸港", pages=[{"panels": [panel]}])
    agent, channel, _ = await make_agent(
        tmp_path,
        comic,
        comic,
        stop("still here"),
        stop("group reply"),
        stop("private reply"),
        stop("done A"),
        stop("done B"),
        conversations={
            "other_private": {
                "kind": "private",
                "scene": "owner_private",
                "channel": "fake-channel",
            }
        },
    )
    settings = {
        "comic-maker": {},
        "image-gen": {
            "config": {"backends": [{"model": "fictional-image", "api_key_ref": "test_key"}]}
        },
    }
    agent.host.configure(agent.cid, plugins=settings)
    await enable(agent.host, "comic-maker")
    agent.config["plugins"].update(dict.fromkeys(settings, {"enabled": True}))
    gates, release_all = hold_capability(agent, monkeypatch, "draw_comic")
    try:
        first = await agent.receive(event(agent))
        await settled(agent)
        second = await agent.receive(event(agent))
        await settled(agent)
        assert set(gates) == {first, second}
        private = await agent.receive(event(agent))
        group = await agent.receive(event(agent, scene="public_group", mention=True))
        other = await agent.receive(event(agent, cid="other_private"))
        await settled(agent)
        assert {intent.trace_id for intent in channel.sent} == {private, group, other}
        assert agent.ledger.health_counts()["tasks"] == {"running": 2, "queued": 0}
        assert agent.ledger.health_counts()["chats"] == {"running": 0, "queued": 0}
        for trace in (first, second):
            gates[trace].set()
            await settled(agent)
            texts, pages = [i for i in channel.sent if i.trace_id == trace]
            assert texts.parts[0].text.startswith("done ") and pages.parts[0].asset == asset(1)
    finally:
        release_all.set()
        await finish(agent)


async def test_waiting_task_ack_deadline_and_cancellation(tmp_path, monkeypatch):
    agent, channel, _ = await make_agent(
        tmp_path,
        *[tool_turn()] * 4,
        stop("chat while queued"),
        stop("done"),
        stop("done"),
        changes={
            "tasks": {"max_concurrent": 1, "default_deadline_seconds": 100},
            "task_reactions": {"enabled": False},
        },
    )
    declare_heavy_echo(agent)
    gates, release_all = hold_capability(agent, monkeypatch)
    try:
        traces = []
        for _ in range(4):
            traces.append(await agent.receive(event(agent)))
            await settled(agent)
        first, queued, cancelled, fourth = traces
        assert set(gates) == {first}
        records = [agent.ledger.get("record", t) for t in traces]
        assert all(r["kind"] == "task" for r in records)
        assert all(r["deadline"] is None for r in records[1:])
        assert agent.ledger.health_counts()["tasks"] == {"running": 1, "queued": 3}
        assert [(i.trace_id, i.parts[0].text) for i in channel.sent] == [(t, ACK) for t in traces]
        normal = await agent.receive(event(agent))
        await settled(agent)
        assert channel.sent[-1].trace_id == normal
        await agent.kernel.cancel(
            agent.cid, event(agent).message.sender, "owner_private", records[2]["task_id"]
        )
        assert agent.ledger.health_counts()["tasks"] == {"running": 1, "queued": 2}
        agent.clock.advance(42)
        gates[first].set()
        await settled(agent)
        assert set(gates) == {first, queued}
        record = agent.ledger.get("record", queued)
        assert datetime.fromisoformat(record["deadline"]) == agent.clock.now() + timedelta(
            seconds=100
        )
        assert [
            (a["kind"], a["wait_seconds"])
            for a in agent.ledger.rows("audit")
            if a["trace_id"] == queued and a["kind"].startswith("task.slot_")
        ] == [("task.slot_wait", 0), ("task.slot_acquired", 42)]
        gates[queued].set()
        await settled(agent)
        assert set(gates) == {first, queued, fourth}
        gates[fourth].set()
        await agent.drain()
        assert agent.ledger.get("record", cancelled)["exec_status"] == "cancelled"
    finally:
        release_all.set()
        await finish(agent)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("permission", "permission"),
        ("scope", "permission"),
        ("disable", "disabled"),
        ("reload", "disabled"),
        ("protection", "protection_mode"),
    ],
)
async def test_waiting_task_rechecks_access_at_execution(tmp_path, change, reason):
    agent, _, _ = await make_agent(
        tmp_path, ECHO, stop("done"), changes={"tasks": {"max_concurrent": 1}}
    )
    declare_heavy_echo(agent)
    agent.kernel.task_slots.request("occupied", None)
    try:
        speaker = (
            event(agent, role="member", scene="public_group", mention=True)
            if change == "protection"
            else event(agent)
        )
        trace = await agent.receive(speaker)
        await settled(agent)
        assert trace in agent.kernel.task_slots.pending
        if change == "permission":
            agent.config["permissions"]["owner"] = []
        elif change == "scope":
            agent.config["tool_scopes"] = {"echo": {"private": []}}
        elif change == "protection":
            agent.protection.active = True
        else:
            await agent.host.apply(agent.host.plan_disable(agent.cid, "echo-tool").plan_id)
            if change == "reload":
                await enable(agent.host, "echo-tool")
        agent.kernel.task_slots.release("occupied")
        await agent.drain()
        [invocation] = agent.ledger.rows("invocation")
        assert invocation["status"] == "denied"
        assert invocation["result"]["error"]["code"] == reason
    finally:
        agent.kernel.task_slots.release("occupied")
        await finish(agent)


@pytest.mark.parametrize("standalone", [False, True])
async def test_aborted_record_releases_slot_after_storage_failure(
    tmp_path, monkeypatch, standalone
):
    from clytie.sdk.types import ToolCall
    from clytie.storage.owner import StorageFailed

    from .test_kernel_service import Capability, new_record, setup

    kernel, _, clock = setup(tmp_path)
    kernel.reactions.enabled = False
    record, invocation, _ = await new_record(kernel)
    trace = record["trace_id"]

    async def abort_after_tool():
        await kernel.execute(
            trace,
            "echo-tool",
            ToolCall(call_id="draw", tool="echo", arguments={}),
            Capability(clock),
            invocation,
        )
        raise StorageFailed()

    try:
        if standalone:

            def fail_acquisition(*args):
                raise StorageFailed()

            monkeypatch.setattr(kernel.ledger, "acquire_task_slot", fail_acquisition)
            job = abort_after_tool()
        else:
            job = await kernel.submit(trace, invocation.actor, abort_after_tool)
        with pytest.raises(StorageFailed):
            await job
        assert trace not in kernel.task_slots.running
    finally:
        await kernel.reactions.drain()
        await kernel.bus.drain()
        kernel.ledger.close()


async def test_next_tool_call_keeps_original_tasks_slot(tmp_path, monkeypatch):
    agent, _, _ = await make_agent(
        tmp_path,
        ECHO,
        ECHO,
        tool("echo", text="another page"),
        stop("done"),
        stop("done"),
        changes={"tasks": {"max_concurrent": 1}},
    )
    gates, release_all = hold_capability(agent, monkeypatch)
    try:
        first = await agent.receive(event(agent))
        await settled(agent)
        second = await agent.receive(event(agent))
        await settled(agent)
        first_call = gates[first]
        first_call.set()
        await settled(agent)
        assert gates[first] is not first_call
        assert agent.kernel.task_slots.running == {first} and second not in gates
        gates[first].set()
        await settled(agent)
        assert agent.kernel.task_slots.running == {second} and second in gates
    finally:
        release_all.set()
        await finish(agent)


@pytest.mark.parametrize(("elapsed", "next_trace"), [(60, "owner"), (61, "member")])
async def test_task_slot_owner_priority_and_starvation_promotion(elapsed, next_trace):
    from clytie.kernel.queue import TaskSlots
    from clytie.sdk.testing import MockClock
    from clytie.sdk.types import Actor

    clock = MockClock()
    slots = TaskSlots(clock, 1)
    actor = Actor(channel_id="fake", actor_id="member", role="member")
    assert slots.request("busy", actor).done()
    member = slots.request("member", actor)
    clock.advance(elapsed)
    owner = slots.request("owner", actor.model_copy(update={"actor_id": "owner", "role": "owner"}))
    assert not member.done() and not owner.done()
    slots.release("busy")
    assert slots.running == {next_trace}
    slots.release(next_trace)
    assert member.done() and owner.done()


@pytest.mark.parametrize("mode", ["wait", "cancel"])
async def test_stop_accounts_for_running_and_queued_background_tasks(tmp_path, monkeypatch, mode):
    agent, _, _ = await make_agent(
        tmp_path,
        ECHO,
        ECHO,
        stop("first"),
        stop("second"),
        changes={"tasks": {"max_concurrent": 1}},
    )
    gates, release_all = hold_capability(agent, monkeypatch)
    runtime = Companion(tmp_path, agent.cid, agent.clock, host=agent.host)
    runtime.agent, runtime.kernel = agent, agent.kernel
    runtime.runtime = SimpleNamespace(close=agent.ledger.close)
    path = agent.ledger.path
    first = await agent.receive(event(agent))
    await settled(agent)
    second = await agent.receive(event(agent))
    await settled(agent)
    try:
        assert agent.ledger.get("record", second)["kind"] == "task"
        shutdown = asyncio.create_task(runtime.stop(mode))
        await settled(agent)
        if mode == "wait":
            assert not shutdown.done()
            gates[first].set()
            await settled(agent)
            assert second in gates and not shutdown.done()
            gates[second].set()
        assert (await shutdown)["state"] == "stopped"
        assert (second in gates) == (mode == "wait")
        ledger = Ledger(path, agent.cid, agent.clock, readonly=True)
        try:
            records = [ledger.get("record", t) for t in (first, second)]
            assert {r["exec_status"] for r in records} == (
                {"ok"} if mode == "wait" else {"cancelled"}
            )
        finally:
            ledger.close()
    finally:
        release_all.set()
        await runtime.stop()
