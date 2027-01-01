"""Committed cancellation at the owned memory command boundary."""

import asyncio
import contextvars
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from clytie.agent.policy import text_parts
from clytie.backup.coordination import run_sync
from clytie.storage.owner import StorageOwner
from clytie.storage.runtime import CompanionResources, bind_handles

from .test_agent import event, finish, make_agent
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


def assert_private(agent, audits, *markers):
    evidence = str(agent.log.entries) + json.dumps(audits, ensure_ascii=False)
    for marker in markers:
        assert marker not in evidence


def enqueue_cancel(loop, owner, cancel, calls, monkeypatch):
    """Hold the current owner command until the public cancel has joined its FIFO."""
    queued = threading.Event()

    def schedule():
        submit = owner.submit

        def observe(function, **options):
            result = submit(function, **options)
            monkeypatch.setattr(owner, "submit", submit)
            queued.set()
            return result

        monkeypatch.setattr(owner, "submit", observe)
        calls.append(asyncio.create_task(cancel()))

    loop.call_soon_threadsafe(schedule, context=contextvars.Context())
    assert queued.wait(5)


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
        "cancel_limit",
        "cancel_hidden",
        "cancel_rollback",
        "denied",
        "miss",
        "other",
        "past",
        "queued_first",
        "queued_late",
    ],
)
async def test_task_memory_command(owned_agent, monkeypatch, case):
    agent, channel, model, owner = owned_agent
    kernel, ledger, memory = agent.kernel, agent.ledger, agent.memory
    incoming = (
        event(agent, scene="public_group", mention=True)
        if case == "cancel_hidden"
        else event(agent)
    )
    private = "fictional azure sail"
    replacement, reason, fault_message = (
        "fictional new sail",
        "fictional private reason",
        "fictional private fault",
    )
    loop = asyncio.get_running_loop()
    calls, attempts, target_reads = [], [], []
    queued = case in {"queued_first", "queued_late"}
    deadline = case in {"deadline", "read_deadline"}
    allowed_write = case in {"denied", "miss", "other", "past"}
    stopped = not allowed_write and case not in {
        "missing",
        "identity",
        "read",
        "unresolved",
        "write",
        "cancel_rollback",
        "queued_late",
    }
    read_error = queued or case in {"read", "unresolved", "read_deadline", "read_cancel"}
    if case in {"confirm", "replace", "forget", "cancel_hidden"}:
        await run_sync(memory.store, lambda: write(agent, private, visibility="private"))
    args = dict(content=private, kind="fact", explicit=True)
    if case in {"replace", "cancel_hidden"}:
        args.update(content=replacement, replaces="[记忆1]")
    call = (
        tool("core_forget", target="[记忆1]", reason=reason)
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
        if case == "cancel_limit":
            session.writes = 5
        if case in {"replace", "forget", "cancel_hidden"}:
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
            elif case == "past":
                with db.transaction():
                    row["deadline"] = "1999-01-01T00:00:00+00:00"
                    db.put("record", trace, row)
            elif allowed_write:
                sender, target = actor, row["task_id"]
                if case == "denied":
                    sender = actor.model_copy(update={"actor_id": "member", "role": "member"})
                else:
                    target = "abcdefab" if target != "abcdefab" else "abcdefac"
                    if case == "other":
                        other = db.open_record(conversation=conversation)
                        other.update(task_id=target, kind="task")
                        with db.transaction():
                            db.put("record", other["trace_id"], other)
                result = kernel._cancel_target(
                    sender, conversation.conversation_id, target, None, None, conversation.scene
                )
                if case == "other":
                    assert result["cancelled"] and result["trace_id"] == other["trace_id"]
                    assert db.get("record", other["trace_id"])["cancelled"]
                else:
                    assert result == ("denied" if case == "denied" else "not_found")
            elif case == "cancel_rollback":
                with pytest.raises(RuntimeError, match="rollback"):
                    with db.transaction():
                        target = kernel._cancel_target_in_transaction(
                            actor,
                            conversation.conversation_id,
                            row["task_id"],
                            None,
                            None,
                            conversation.scene,
                        )
                        assert target["cancelled"]
                        raise RuntimeError("rollback")
            elif stopped and not queued:
                result = kernel._cancel_target(
                    actor,
                    conversation.conversation_id,
                    row["task_id"],
                    None,
                    None,
                    conversation.scene,
                )
                assert result["cancelled"]

            if case == "cancel_hidden":
                get_raw = resources.memory.get_raw

                def read_target(key):
                    target_reads.append(key)
                    return get_raw(key)

                patch.setattr(resources.memory, "get_raw", read_target)
            if read_error or case in {"missing", "identity"}:
                get = db.get
                reads = 0

                def fault(table, key):
                    nonlocal reads
                    if table == "record" and key == trace:
                        if queued:
                            reads += 1
                            if reads == (1 if case == "queued_first" else 2):
                                enqueue_cancel(
                                    loop,
                                    owner,
                                    lambda: kernel.cancel(
                                        agent.cid,
                                        actor,
                                        conversation.conversation_id,
                                        task_id=row["task_id"],
                                    ),
                                    calls,
                                    monkeypatch,
                                )
                            if reads > 1:
                                return get(table, key)
                        if read_error:
                            raise sqlite3.OperationalError(fault_message)
                        return None if case == "missing" else dict(row, companion_id="other")
                    return get(table, key)

                if case == "unresolved" or queued:
                    monkeypatch.setattr(db, "get", fault)
                else:
                    patch.setattr(db, "get", fault)
            elif case == "write":

                def fail(*args, **kwargs):
                    attempts.append(True)
                    raise sqlite3.OperationalError(fault_message)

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
    if queued:
        assert await asyncio.gather(*calls) == ["cancelled" if stopped else "already_finished"]
    assert len(pending) == 1
    await pending[0].result()
    assert not target_reads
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
            assert trace not in kernel.task_slots.running
            with closing(sqlite3.connect(ledger.path.as_uri() + "?mode=ro", uri=True)) as db:
                row = json.loads(
                    db.execute("SELECT data FROM record WHERE id=?", (trace,)).fetchone()[0]
                )
                audits = [json.loads(r[0]) for r in db.execute("SELECT data FROM audit")]
            assert row["exec_status"] == "running" and not row["notified"]
            assert [a["code"] for a in audits if a["kind"] == "agent.failed"] == [
                "storage_owner_failed"
            ]
            assert not [a for a in audits if a["kind"] == "core.tool"]
            assert_private(agent, audits, private, replacement, reason, fault_message)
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
    assert_private(agent, audits, private, replacement, reason, fault_message)
    assert row["cancelled"] == stopped
    assert row["notified"] and len(summaries) == 1
    assert responsibility.released and owner.status()["finalizers"] == 0
    assert trace not in kernel.task_slots.running
    if allowed_write:
        assert session.writes == len(changes) == len(after["records"]) == 1
        assert [(r[1], r[7]) for r in after["revisions"]] == [(1, trace)]
        assert [(a["trace_id"], a["status"]) for a in tools] == [(trace, "ok")]
        cancels = [a for a in audits if a["kind"] == "cancel_requested"]
        assert [a["allowed"] for a in cancels] == {"other": [True], "denied": [False]}.get(case, [])
        if case == "past":
            assert row["deadline"] < tools[0]["at"]
        return
    if case == "cancel_rollback":
        assert row["exec_status"] == "ok" and len(model.requests) == 2 and len(channel.sent) == 1
        assert session.writes == len(changes) == len(after["records"]) == 1
        assert [a["status"] for a in tools] == ["ok"]
        assert not kernel.tokens[trace].cancelled
        return
    if case == "write":
        assert attempts == [True]
        assert [e[:2] for e in agent.log.entries if e[1] == "memory.operation_failed"] == [
            ("warning", "memory.operation_failed")
        ]
        assert fault_message not in str(model.requests)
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
    if case == "queued_late":
        assert not kernel.tokens[trace].cancelled


@pytest.mark.parametrize("case", ["forget", "bad_forget", "bad_replace"])
async def test_memory_target_privacy(owned_agent, monkeypatch, case):
    agent, channel, model, owner = owned_agent
    memory = agent.memory
    text, label = "虚构纸鸢和望远镜", "[记忆1]"
    reason, marker = "fictional private reason", "fictional malformed field"
    await run_sync(memory.store, lambda: write(agent, text, explicit=True, visibility="private"))
    batch = tool_turn(text="")
    replace = case == "bad_replace"
    change = (
        tool("core_remember", replaces=label, kind="fact", content="虚构纸鸢和指南针")
        if replace
        else tool("core_forget", target=label, reason=reason)
    )
    batch["tool_calls"].extend(change["tool_calls"])
    model.turns.extend([batch, FINAL])
    execute = memory.execute
    attempts = []

    async def intercept(trace, conversation, actor, call, token, **kwargs):
        key, revision = memory.session(trace).references[label]
        assert revision == 1 and kwargs["task_companion"] == agent.cid
        attempts.append(dict(call.arguments))

        def corrupt(resources, command):
            db = resources.memory.db
            row = json.loads(
                db.execute("SELECT data FROM records WHERE id=?", (key,)).fetchone()[0]
            )
            row["content"] = {marker: 1}
            with db:
                db.execute("UPDATE records SET data=? WHERE id=?", (json.dumps(row), key))

        if case != "forget":
            await owner.execute(corrupt)
        return await execute(trace, conversation, actor, call, token, **kwargs)

    monkeypatch.setattr(memory, "execute", intercept)
    trace = await agent.receive(event(agent, text))
    await agent.drain()
    assert attempts == [change["tool_calls"][0]["arguments"]]
    assert len(model.requests) == 2 and len(channel.sent) == 1
    audits = await run_sync(agent.ledger, agent.ledger.rows, "audit")
    assert_private(agent, audits, reason, marker)
    (result,) = [a for a in audits if a["kind"] == "core.tool"]
    assert result["trace_id"] == trace and result["tool"] == change["tool_calls"][0]["tool"]
    messages = model.requests[-1].messages
    calls = [c for m in messages for c in m.tool_calls]
    replies = [m for m in messages if m.role == "tool"]
    assert [c.call_id for c in calls] == [m.tool_call_id for m in replies] == ["first", "fake-call"]
    assert calls[0].model_dump() == batch["tool_calls"][0]
    assert calls[1].arguments == (attempts[0] if replace else {"target": label})
    assert reason not in str(model.requests) and marker not in str(model.requests)
    revisions = snapshot(memory.store.path)["revisions"]
    if case == "forget":
        assert result["status"] == "ok" and len(revisions) == 2
        assert revisions[-1][7] == trace and revisions[-1][-1] == reason
        assert text_parts(replies[-1].parts) == "已经不会再提了"
    else:
        assert result["status"] == "error" and result["error"]["code"] == "memory_unavailable"
        assert len(revisions) == 1 and text_parts(replies[-1].parts) == "这次没有记住，请稍后再试"
        assert [e[0] for e in agent.log.entries if e[1] == "memory.operation_failed"] == ["warning"]


@pytest.mark.parametrize("case", ["rollback", "lost_ack", "after", "unknown", "audit"])
async def test_task_write_outcome(owned_agent, monkeypatch, case):
    agent, channel, model, owner = owned_agent
    kernel, ledger, memory = agent.kernel, agent.ledger, agent.memory
    text, fault = "fictional orange sail", "fictional private exception"
    model.turns.extend(
        [tool_turn(text=""), tool("core_remember", content=text, kind="fact"), FINAL]
    )
    attempts, changes, summaries, checks = [], [], [], []
    memory.changed = lambda: changes.append(True)

    async def completed(summary):
        summaries.append(summary)

    kernel.task_completed = completed
    execute = memory.execute

    def install(resources, command):
        store = resources.memory
        db, transaction, audit = store.db, store.transaction, resources.ledger.audit

        class Connection:
            unreadable = False

            def __getattr__(self, name):
                return getattr(db, name)

            def execute(self, *args):
                if self.unreadable:
                    raise sqlite3.OperationalError(fault)
                return db.execute(*args)

            def commit(self):
                if case == "rollback":
                    raise sqlite3.OperationalError(fault)
                db.commit()
                self.unreadable = case == "unknown"
                if case in {"lost_ack", "unknown"}:
                    raise sqlite3.OperationalError(fault)

        @contextmanager
        def write_transaction():
            with transaction():
                yield
            if case == "after":
                raise sqlite3.OperationalError(fault)

        original = store.write

        def write_once(*args, **kwargs):
            attempts.append(True)
            with monkeypatch.context() as patch:
                patch.setattr(store, "db", Connection())
                patch.setattr(store, "transaction", write_transaction)
                return original(*args, **kwargs)

        def record(kind, **kwargs):
            if case == "audit" and kind == "core.tool":
                raise sqlite3.OperationalError(fault)
            return audit(kind, **kwargs)

        monkeypatch.setattr(store, "write", write_once)
        monkeypatch.setattr(resources.ledger, "audit", record)

    async def intercept(trace, *args, **kwargs):
        checks.append((snapshot(memory.store.path), kwargs["finalization"]))
        await owner.submit(install).result()
        return await execute(trace, *args, **kwargs)

    monkeypatch.setattr(memory, "execute", intercept)
    trace = await agent.receive(event(agent))
    await agent.drain()
    ((before, responsibility),) = checks
    await spin(lambda: not responsibility.tasks and not responsibility.leases)
    try:
        assert attempts == [True] and trace not in kernel.task_slots.running
        after = snapshot(memory.store.path)
        if case == "rollback":
            assert before == after and not changes
        else:
            assert len(after["records"]) == len(after["revisions"]) == 1
            assert after["revisions"][0][7] == trace
        row = await run_sync(ledger, ledger.get, "record", trace)
        audits = await run_sync(ledger, ledger.rows, "audit")
        tools = [a for a in audits if a["kind"] == "core.tool"]
        assert_private(agent, audits, text, fault)
        assert fault not in str(model.requests)
        if case in {"unknown", "audit"}:
            assert responsibility.failed and not responsibility.released
            assert owner.status()["finalizers"] == 1
            assert row["exec_status"] == "running" and not row["notified"] and not summaries
            assert not tools and len(model.requests) == 2
            assert not channel.sent and not await run_sync(ledger, ledger.intents, trace)
            assert [a["code"] for a in audits if a["kind"] == "agent.failed"] == [
                "storage_owner_failed"
            ]
        else:
            assert responsibility.released and owner.status()["finalizers"] == 0
            assert row["exec_status"] == summaries[0].status == "ok" and row["notified"]
            assert len(model.requests) == 3 and len(channel.sent) == 1 and len(tools) == 1
            if case == "rollback":
                assert tools[0]["error"]["code"] == "memory_unavailable"
                assert "这次没有记住" in str(model.requests[-1])
                assert any(
                    e[:2] == ("warning", "memory.operation_failed") for e in agent.log.entries
                )
            else:
                assert tools[0]["status"] == "ok" and changes == [True]
                assert "记下了" in str(model.requests[-1]) and "这次没有记住" not in str(
                    model.requests[-1]
                )
    finally:
        if responsibility.failed:
            monkeypatch.undo()
            await kernel.seal(trace, "error", error={"code": "storage_owner_failed", "message": ""})
            responsibility.failed = False
            responsibility.release()


@pytest.mark.parametrize("case", ["healthy", "field", "json"])
async def test_chat_remember_private_failure(tmp_path, monkeypatch, case):
    agent, channel, model = await make_agent(
        tmp_path,
        tool("core_remember", content="虚构的月球花园", kind="fact"),
        {"finish": "stop", "text": "继续聊吧"},
    )
    store = agent.memory.store
    write(agent, "虚构的旧星图", visibility="private")
    await agent._memory_rebuilding  # Finish indexing the seed before simulating disk damage.
    marker = "fictional malformed detail"
    if case != "healthy":
        row = json.loads(store.db.execute("SELECT data FROM records").fetchone()[0])
        row["content"] = {marker: 1}
        data = json.dumps(row) if case == "field" else "{" + marker
        with store.db:
            store.db.execute("UPDATE records SET data=?", (data,))
    before = snapshot(store.path)
    attempts, changes = [], []
    original = store.write

    def counted(*args, **kwargs):
        attempts.append(kwargs["trace"])
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "write", counted)
    monkeypatch.setattr(store, "changed", lambda: changes.append(True))
    trace = await agent.receive(event(agent, "我喜欢虚构的月球花园"))
    await agent.drain()
    await finish(agent)
    with closing(sqlite3.connect(agent.ledger.path.as_uri() + "?mode=ro", uri=True)) as db:
        audits = [json.loads(r[0]) for r in db.execute("SELECT data FROM audit")]
        assert json.loads(db.execute("SELECT data FROM record").fetchone()[0])["kind"] == "chat"
    after = snapshot(store.path)
    assert attempts == [trace] and len(model.requests) == 2 and len(channel.sent) == 1
    (result,) = [a for a in audits if a["kind"] == "core.tool"]
    assert result["trace_id"] == trace and result["tool"] == "core_remember"
    (reply,) = [m for m in model.requests[1].messages if m.role == "tool"]
    assert reply.tool_call_id == "fake-call"
    warnings = [e[0] for e in agent.log.entries if e[1] == "memory.operation_failed"]
    assert_private(agent, audits, marker, "validation error", "JSONDecodeError")
    for detail in (marker, "validation error", "JSONDecodeError", "input_value"):
        assert detail not in str(channel.sent) and detail not in str(model.requests)
    if case == "healthy":
        assert changes == [True] and not warnings and result["status"] == "ok"
        assert len(after["revisions"]) == 2 and after["revisions"][-1][7] == trace
        assert text_parts(reply.parts) == "记下了"
    else:
        assert not changes and after["revisions"] == before["revisions"]
        assert after["records"] == before["records"]
        assert text_parts(reply.parts) == "这次没有记住，请稍后再试"
        assert result["status"] == "error" and result["error"]["code"] == "memory_unavailable"
        assert warnings == ["warning"]
