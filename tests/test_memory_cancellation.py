"""Committed cancellation at the owned memory command boundary."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from clytie.backup.coordination import run_sync
from clytie.storage.owner import StorageOwner
from clytie.storage.runtime import CompanionResources, bind_handles

from .test_agent import event, make_agent
from .test_memory_agent import tool, write
from .test_storage_kernel_finalizers import spin
from .test_task_ack import FINAL, declare_heavy_echo, tool_turn


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in (
                "records",
                "revisions",
                "keywords",
                "revision_origins",
                "metadata",
                "audit",
            )
        }


@pytest.fixture
async def owned_agent(tmp_path):
    async def storage(host, config, instance, path):
        runtime = SimpleNamespace(cid="companion_a", path=path)
        host.memory_config[runtime.cid] = config, instance
        owner = await StorageOwner.start(
            lambda: CompanionResources(host, runtime, {}),
            companion_id=runtime.cid,
            clock=host.clock,
        )
        return bind_handles(owner, host, runtime)

    agent, channel, model = await make_agent(
        tmp_path, storage=storage, changes={"task_reactions": {"enabled": False}}
    )
    declare_heavy_echo(agent)
    owner = agent.host.storage_owners[agent.cid]
    try:
        yield agent, channel, model, owner
    finally:
        await agent.host.close()
        await asyncio.wait_for(owner.close(), 5)  # noqa: TID251 -- detect leaked owner leases


@pytest.mark.parametrize(
    "case",
    [
        "add",
        "confirm",
        "replace",
        "forget",
        "deadline",
        "second",
        "missing",
        "unresolved",
        "identity",
        "read",
        "read_deadline",
        "read_cancel",
        "write",
    ],
)
async def test_task_memory_command(owned_agent, monkeypatch, case):
    agent, channel, model, owner = owned_agent
    kernel, ledger, memory = agent.kernel, agent.ledger, agent.memory
    incoming = event(agent)
    private = "fictional azure sail"
    deadline = case in {"deadline", "read_deadline"}
    stopped = case not in {"missing", "identity", "read", "unresolved", "write"}
    read_error = case in {"read", "unresolved", "read_deadline", "read_cancel"}
    if case in {"confirm", "replace", "forget"}:
        await run_sync(memory.store, lambda: write(agent, private, visibility="private"))
    args = dict(content=private, kind="fact", explicit=True)
    if case == "replace":
        args.update(content="fictional new sail", replaces="[记忆1]")
    call = (
        tool("core_forget", target="[记忆1]", reason="fictional")
        if case == "forget"
        else tool("core_remember", **args)
    )
    first = tool_turn(text="")
    if case == "second":
        first["tool_calls"].append(
            dict(
                call["tool_calls"][0],
                call_id="early",
                arguments={"kind": "fact", "content": "fictional early write"},
            )
        )
    if case in {"forget", "second", "deadline"}:
        model.turns.extend([first, call, FINAL])
    else:
        first["tool_calls"].extend(call["tool_calls"])
        model.turns.extend([first, FINAL])

    changes, summaries, checks = [], [], []
    memory.changed = lambda: changes.append(True)

    async def completed(summary):
        summaries.append(summary)

    kernel.task_completed = completed
    execute = memory.execute
    pending = []
    submit = owner.submit

    async def intercept(trace, conversation, actor, request, token, **kwargs):
        if request.call_id == "early":
            return await execute(trace, conversation, actor, request, token, **kwargs)
        session = memory.session(trace)
        if case in {"replace", "forget"}:
            rows = await run_sync(memory.store, memory.store.all_records)
            session.references["[记忆1]"] = rows[0].record_id, rows[0].revision
        before = snapshot(memory.store.path)
        checks.append((before, session, session.writes, len(changes), kwargs["finalization"]))

        # Put the transaction immediately ahead of the memory command, after
        # any loop-side checks. Deliberately withhold token notification.
        def intervene(resources, command):
            db = resources.ledger
            row = db.get("record", trace)
            assert row["deadline"] and row["slot_acquired_at"] and not token.cancelled
            if deadline:
                db.expire_task(trace)
            elif stopped:
                result = kernel._cancel_target(
                    actor,
                    conversation.conversation_id,
                    row["task_id"],
                    None,
                    None,
                    conversation.scene,
                )
                assert result["cancelled"]

            if read_error or case in {"missing", "identity"}:
                get = db.get

                def fault(table, key):
                    if table == "record" and key == trace:
                        if read_error:
                            raise sqlite3.OperationalError(private)
                        return None if case == "missing" else dict(row, companion_id="other")
                    return get(table, key)

                if case == "unresolved":
                    monkeypatch.setattr(db, "get", fault)
                else:
                    patch.setattr(db, "get", fault)
            elif case == "write":

                def fail(*args, **kwargs):
                    raise sqlite3.OperationalError(private)

                patch.setattr(resources.memory, "write", fail)
            assert not token.cancelled

        def enqueue(function, **options):
            if options.get("cancel_token") is token:
                pending.append(submit(intervene))
            return submit(function, **options)

        with monkeypatch.context() as patch:
            patch.setattr(owner, "submit", enqueue)
            return await execute(trace, conversation, actor, request, token, **kwargs)

    monkeypatch.setattr(memory, "execute", intercept)
    trace = await agent.receive(incoming)
    await agent.drain()
    assert len(pending) == 1
    await pending[0].result()
    assert len(checks) == 1
    before, session, writes, notices, responsibility = checks[0]
    if case == "unresolved":
        await spin(lambda: not responsibility.tasks and not responsibility.leases)
        try:
            assert responsibility.failed and not responsibility.released
            assert owner.status()["finalizers"] == 1 and not summaries
            assert not channel.sent and len(model.requests) == 1
            assert before == snapshot(memory.store.path) and session.writes == 0
            assert private not in str(agent.log.entries)
            assert any(msg == "agent.settlement_failed" for _, msg, _ in agent.log.entries)
        finally:
            # Only the test repairs the injected read fault and settles the record.
            monkeypatch.undo()
            await kernel.seal(trace, "error", error={"code": "storage_owner_failed", "message": ""})
            responsibility.failed = False
            responsibility.release()
        return
    await spin(lambda: owner.status()["finalizers"] == 0)
    row = await run_sync(ledger, ledger.get, "record", trace)
    audits = await run_sync(ledger, ledger.rows, "audit")
    tools = [a for a in audits if a["kind"] == "core.tool"]
    after = snapshot(memory.store.path)
    assert private not in json.dumps(audits)
    assert row["cancelled"] == stopped
    assert row["notified"] and len(summaries) == 1
    assert responsibility.released and owner.status()["finalizers"] == 0
    assert trace not in kernel.task_slots.running
    if case == "write":
        assert row["exec_status"] == "ok" and len(model.requests) == 2
        assert len(channel.sent) == 1 and session.writes == 1
        assert len(tools) == 1 and tools[0]["error"]["code"] == "memory_unavailable"
        assert before == after
        return
    assert before == after and session.writes == writes and len(changes) == notices
    assert [a["status"] for a in tools] == (["ok"] if case == "second" else [])
    if case == "second":
        assert len(after["records"]) == 1 and writes == 1
    assert len(model.requests) == (2 if case in {"forget", "second", "deadline"} else 1)
    assert not channel.sent and not await run_sync(ledger, ledger.intents, trace)
    assert row["exec_status"] == summaries[0].status == ("cancelled" if stopped else "error")
    code = ("deadline" if deadline else "cancelled") if stopped else "storage_owner_failed"
    assert row["error"]["code"] == summaries[0].error_code == code
    if read_error or case in {"missing", "identity"}:
        assert [a["code"] for a in audits if a["kind"] == "agent.failed"] == [
            "storage_owner_failed"
        ]
    if stopped:
        assert kernel.tokens[trace].reason == code
        if not deadline:
            assert any(a["kind"] == "cancel_requested" and a["allowed"] for a in audits)
