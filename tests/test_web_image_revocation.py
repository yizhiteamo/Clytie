"""Revocation between a successful storage read and the next image grant."""

import asyncio
import re
import threading

import pytest

from clytie.agent import image_inputs
from clytie.agent.routing import error
from clytie.agent.web_sharing import Selection, Sharing
from clytie.assets import store
from clytie.backup.coordination import run_sync
from clytie.kernel import service
from clytie.kernel.delivery import OwnedFinalization
from clytie.plugin_host.invocations import Frame
from clytie.sdk.types import ImagePart, ModelTurn, Receipt, TextPart, ToolResult

from . import test_agent
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_agent import event
from .test_agent_materials import ARTICLE, context_text, tool_round
from .test_agent_placeholders import with_parts
from .test_storage_agent import storage  # noqa: F401
from .test_tool_image_inputs import assembled, tool_turn
from .test_web_image_context import start_web_reader
from .test_web_sharing import choose, enable_structured_model, photos, read_page, setup


@pytest.fixture
def owned_agent(storage, monkeypatch):  # noqa: F811
    from clytie.memory.store import MemoryStore
    from clytie.storage.handle import StoreHandle

    owner, ledger, clock = storage
    host = test_agent.host

    def owned_host(*args, **kw):
        h = host(*args, **kw)
        memory = StoreHandle(
            owner,
            "memory",
            MemoryStore,
            {"clock": clock, "config": {}, "instance": {}, "transient": False},
        )
        h.memory_resources["companion_a"] = (memory, None)
        h.storage_owners["companion_a"] = owner
        return h

    monkeypatch.setattr(test_agent, "host", owned_host)
    monkeypatch.setattr(test_agent, "Ledger", lambda *args: ledger)
    monkeypatch.setattr(test_agent, "MockClock", lambda: clock)


class LiveSource:
    def __init__(self, agent, model):
        self.a = agent
        self.model = model
        self.first = event(agent)
        self.ready = asyncio.Event()
        self.release = asyncio.Event()
        self.committed = asyncio.Event()
        self.resume = asyncio.Event()
        self.cancelling = None

    async def hold(self, req, cancel):
        self.asset = next(p.asset for msg in req.messages for p in msg.parts if p.type == "image")
        self.ready.set()
        await self.release.wait()
        return ModelTurn(usage={}, **choose(text="fixture"))

    async def start(self, monkeypatch, page):
        a = self.a
        self.model.turns.extend([page, self.hold])
        self.trace = await a.receive(self.first)
        waiter = asyncio.create_task(self.ready.wait())
        try:
            await asyncio.wait(
                {waiter, a.kernel.queued[self.trace]}, return_when=asyncio.FIRST_COMPLETED
            )
            assert self.ready.is_set(), len(self.model.requests)
        finally:
            waiter.cancel()
        row = await self.record(self.trace)
        self.task_id = row["task_id"]
        assert self.task_id and not row["finished_at"]

        async def intercept(ledger, fn, *args, **kwargs):
            result = await run_sync(ledger, fn, *args, **kwargs)
            if fn == a.kernel._cancel_target and isinstance(result, dict):
                self.committed.set()
                await self.resume.wait()
            return result

        monkeypatch.setattr(service, "run_sync", intercept)

    async def record(self, trace):
        return await run_sync(self.a.ledger, self.a.ledger.get, "record", trace)

    async def cancel(self, target=None, incoming=None):
        a = self.a
        trace = target or self.trace
        with service.record_scope(None):
            self.cancelling = asyncio.create_task(
                a.kernel.cancel(
                    a.cid,
                    self.first.message.sender,
                    "owner_private",
                    None if incoming else self.task_id,
                    reply_to=incoming.message.ref if incoming else None,
                )
            )
        waiter = asyncio.create_task(self.committed.wait())
        try:
            await asyncio.wait({waiter, self.cancelling}, return_when=asyncio.FIRST_COMPLETED)
            assert self.committed.is_set()
        finally:
            waiter.cancel()
        assert (await self.record(trace))["cancelled"]
        assert not a.kernel.tokens[trace].cancelled

    async def reply(self, incoming):
        trace = await self.a.receive(incoming)
        await self.a.kernel.queued[trace]
        assert not (await self.record(trace))["cancelled"]
        return trace

    async def close(self):
        self.resume.set()
        self.release.set()
        try:
            if self.cancelling:
                assert await self.cancelling == "cancelled"
        finally:
            await self.a.drain()
            await self.a.host.close()


def web_number(req):
    return int(re.search(r"\[网页图片 #(\d+)", context_text(req))[1])


@pytest.mark.parametrize(
    "case", ["normal", "before", "after", "retry", "fallback", "denied", "rollback"]
)
async def test_source_cancel_at_model_handoff(tmp_path, monkeypatch, owned_agent, case):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        formats=("GIF", False),
        model_outage={"retry_backoff_seconds": [0] if case == "retry" else []},
    )
    source = LiveSource(a, m)
    if case == "fallback":
        a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
        a.routing.chain("chat")
        a.routing.image_replies.add(a.routing.chains["model"][1][0])
    try:
        await source.start(monkeypatch, read_page(3, image_task=True))
        picks = []
        grants = []
        observed = []
        reads = []
        read = OwnedFinalization.read
        access = store.model_image_access
        invoke = a.host.invoke

        async def view(req, cancel):
            picks.append(web_number(req))
            return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": picks}))

        async def delayed(owner, fn, *args, **kwargs):
            if getattr(fn, "__func__", None) is not Sharing.readable or not picks:
                return await read(owner, fn, *args, **kwargs)
            # The view command validates positions before the next model attempt.
            if not getattr(fn.__self__, "actor", None):
                return await read(owner, fn, *args, **kwargs)
            if case == "before":
                await source.cancel()
            result = await read(owner, fn, *args, **kwargs)
            reads.append(bool(result))
            if case == "after" or (case in ("retry", "fallback") and len(reads) == 2):
                await source.cancel()
            if case == "denied":
                assert (
                    await a.kernel.cancel(
                        a.cid,
                        event(a, role="member").message.sender,
                        "owner_private",
                        source.task_id,
                    )
                    == "denied"
                )
            if case == "rollback":

                def rollback():
                    with a.ledger.transaction():
                        row = a.ledger.get("record", source.trace)
                        row["cancelled"] = True
                        a.ledger.put("record", source.trace, row)
                        raise ValueError("rollback")

                with pytest.raises(ValueError, match="rollback"):
                    await run_sync(a.ledger, rollback)
            return result

        def grant(cid, pid, refs, **kwargs):
            if picks:
                grants.append((pid, refs))
            return access(cid, pid, refs, **kwargs)

        async def observe(req, cancel):
            reader = a.host.asset_store.bind(a.cid, grants[-1][0])
            try:
                data = await reader.read(source.asset.asset_id)
            except KeyError:
                data = None
            observed.append((req, data))
            if case in ("retry", "fallback") and len(observed) == 1:
                return error("transient")
            return ModelTurn(usage={}, **choose(text="fixture"))

        async def fallback(cid, pid, point, key, *args, **kwargs):
            if point == "model" and pid == "fallback":
                return await observe(*args)
            return await invoke(cid, pid, point, key, *args, **kwargs)

        monkeypatch.setattr(OwnedFinalization, "read", delayed)
        monkeypatch.setattr(store, "model_image_access", grant)
        monkeypatch.setattr(a.host, "invoke", fallback)
        m.turns.extend([view, observe, observe])
        await source.reply(event(a, reply_to=source.first.message.ref))
        assert reads == [case != "before"] * (2 if case in ("retry", "fallback") else 1)
        assert len(grants) == len(observed) == len(reads)
        assert grants[-1][0] == ("fallback" if case == "fallback" else "fake-model")
        for i, (req, data) in enumerate(observed):
            revoked = i == len(reads) - 1 and case in ("after", "before", "retry", "fallback")
            refs = [p.asset for msg in req.messages for p in msg.parts if p.type == "image"]
            assert refs == grants[i][1] == ([] if revoked else [source.asset])
            assert [x.number for x in req.reply_image_candidates] == ([] if revoked else picks)
            assert bool(data) is not revoked
            if revoked:
                assert f"网页图片 #{picks[0]}，已失效" in context_text(req)
    finally:
        await source.close()


@pytest.mark.parametrize("mode", ["mixed", "ordinary", "normal"])
async def test_source_cancel_before_first_v3_alias(tmp_path, monkeypatch, owned_agent, mode):
    a, m, caller, _ = await assembled(tmp_path)
    source = LiveSource(a, m)
    try:
        await start_web_reader(a, monkeypatch)
        enable_structured_model(a, monkeypatch)
        a.features = a.features.model_copy(update={"supports_image_reply": True})
        a.config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
        await source.start(
            monkeypatch, tool_round("read_url", {"url": ARTICLE["url"], "image_task": True})
        )
        read = image_inputs.run_sync
        grant = Frame.grant
        prepare = caller.prepare
        aliases = []
        prepared = []
        batches = []

        async def delayed(ledger, fn, selected):
            result = await read(ledger, fn, selected)
            batches.append([bool(s.web_host) for n, s in selected])
            if mode != "normal":
                await source.cancel()
            return result

        def capture(frame, asset):
            ref = grant(frame, asset)
            aliases.append(ref)
            return ref

        async def select(req, cancel):
            n = int(re.search(r"\[图片 #(\d+)", context_text(req))[1])
            return ModelTurn(
                usage={}, **tool_turn([n] if mode == "ordinary" else [n, web_number(req)])
            )

        async def observe(call, inv):
            prepared.append([await caller.ctx.assets.read(ref.asset_id) for ref in inv.images])
            return await prepare(call, inv)

        async def execute(plan, inv, cancel):
            return ToolResult(call_id=plan.data["call_id"], status="ok", content="ok", data={})

        caller.prepare, caller.run_tool = observe, execute
        monkeypatch.setattr(image_inputs, "run_sync", delayed)
        monkeypatch.setattr(Frame, "grant", capture)
        m.turns.append(select)
        incoming = event(a, reply_to=source.first.message.ref)
        await source.reply(
            with_parts(incoming, [*incoming.message.parts, ImagePart(raw_ref="red")])
        )
        assert batches == ([[False]] if mode == "ordinary" else [[False, True]])
        expected = {"mixed": 0, "ordinary": 1, "normal": 2}[mode]
        assert len(aliases) == expected
        assert [len(batch) for batch in prepared] == ([expected] if expected else [])
        for ref in aliases:
            with pytest.raises(KeyError):
                await caller.ctx.assets.read(ref.asset_id)
    finally:
        await source.close()


@pytest.mark.parametrize("mode", ["first", "retry", "delivered", "second", "normal"])
async def test_source_cancel_at_platform_handoff(tmp_path, monkeypatch, owned_agent, mode):
    a, c, m = await setup(tmp_path, monkeypatch, formats=("GIF", False))
    source = LiveSource(a, m)
    try:
        await source.start(monkeypatch, read_page(image_task=True))
        read = OwnedFinalization.read
        grant = Selection.grant
        send = c.send
        features = c.features().model_copy(update={"max_images_per_message": 1})
        c.features = lambda: features
        a.kernel.delivery.backoff = [0]
        calls = []
        grants = []
        gates = []
        reader = a.host.asset_store.bind(a.cid, "fake-channel")

        async def view(req, cancel):
            numbers = sorted(set(map(int, re.findall(r"\[网页图片 #(\d+)", context_text(req)))))
            return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": numbers}))

        async def select(req, cancel):
            numbers = [x.number for x in req.reply_image_candidates]
            return ModelTurn(usage={}, **choose(*numbers[: 2 if mode == "second" else 1]))

        async def delayed(owner, fn, *args, **kwargs):
            result = await read(owner, fn, *args, **kwargs)
            if getattr(fn, "__func__", None) is Selection.delivery_state:
                gates.append(bool(result[1]))
                if mode in ("first", "retry", "second") and len(gates) == (
                    1 if mode == "first" else 2
                ):
                    await source.cancel()
            return result

        def capture(selection, intent, token):
            grants.append(intent.intent_id)
            return grant(selection, intent, token)

        async def platform(intent, token):
            if intent.parts[0].type == "image":
                calls.append(intent.intent_id)
                assert await reader.read(intent.parts[0].asset.asset_id)
                if mode == "retry" and len(calls) == 1:
                    return Receipt(
                        intent_id=intent.intent_id,
                        status="failed",
                        error={"code": "transient", "message": ""},
                        at=a.clock.now(),
                    )
                if mode == "delivered":
                    await source.cancel()
            return await send(intent, token)

        monkeypatch.setattr(OwnedFinalization, "read", delayed)
        monkeypatch.setattr(Selection, "grant", capture)
        c.send = platform
        m.turns.extend([view, select])
        trace = await source.reply(event(a, reply_to=source.first.message.ref))
        rows = [
            i
            for i in await run_sync(a.ledger, a.ledger.intents, trace)
            if i.get("web_image_sources")
        ]
        assert gates == [True] * (2 if mode in ("retry", "second") else 1)
        assert grants == calls and len(calls) == int(mode != "first")
        expected = {"first": ["failed"], "retry": ["failed"], "second": ["sent", "failed"]}.get(
            mode, ["sent"]
        )
        assert [i["status"] for i in rows] == expected
        assert len(photos(c)) == expected.count("sent")
        receipts = [
            attempt["receipt"]["status"]
            for attempt in await run_sync(a.ledger, a.ledger.rows, "attempt")
            if attempt["intent_id"] in {i["intent_id"] for i in rows}
        ]
        assert receipts == (["failed", "failed"] if mode == "retry" else expected)
        with pytest.raises(KeyError):
            await reader.read(source.asset.asset_id)
    finally:
        await source.close()


@pytest.mark.parametrize("case", ["independent", "same_record", "current_reply"])
async def test_cancel_only_the_affected_record(tmp_path, monkeypatch, owned_agent, case):
    a, c, m = await setup(tmp_path, monkeypatch, formats=("GIF", False))
    source = LiveSource(a, m)
    try:
        await source.start(monkeypatch, read_page(3, image_task=True))
        incoming = event(a, reply_to=source.first.message.ref)
        read = OwnedFinalization.read
        grant = Selection.grant
        grants, gates = [], []

        async def select(req, cancel):
            return ModelTurn(usage={}, **choose(req.reply_image_candidates[-1].number))

        async def view(req, cancel):
            return ModelTurn(
                usage={}, **tool_round("core_view_image", {"numbers": [web_number(req)]})
            )

        async def delayed(owner, fn, *args, **kwargs):
            result = await read(owner, fn, *args, **kwargs)
            if getattr(fn, "__func__", None) is Selection.delivery_state:
                record, valid = result
                b = record["trace_id"]
                (item,) = valid.values()
                gates.append((item.trace, b, item.asset.asset_id))
                if case == "independent":
                    await source.cancel()
                else:
                    await source.cancel(b, incoming)
            return result

        def capture(selection, intent, token):
            grants.append(intent.intent_id)
            return grant(selection, intent, token)

        monkeypatch.setattr(OwnedFinalization, "read", delayed)
        monkeypatch.setattr(Selection, "grant", capture)
        # The second page yields identical bytes under a separate invocation.
        m.turns.extend([view if case == "current_reply" else read_page(3), select])
        trace = await a.receive(incoming)
        await a.kernel.queued[trace]
        assert gates == [
            (source.trace if case == "current_reply" else trace, trace, source.asset.asset_id)
        ]
        assert (await source.record(source.trace))["cancelled"] == (case == "independent")
        assert (await source.record(trace))["cancelled"] == (case != "independent")
        assert len(grants) == len(photos(c)) == int(case == "independent")
        if case == "independent":
            assert (
                await a.kernel.cancel(
                    a.cid, incoming.message.sender, "owner_private", reply_to=incoming.message.ref
                )
                == "already_finished"
            )
    finally:
        await source.close()


@pytest.mark.parametrize("disable", ["never", "before", "after", "replace", "replace_two"])
async def test_split_caption_source_lifetime(tmp_path, monkeypatch, owned_agent, disable):
    """Stop a real source instance on the loop while the storage owner is paused."""
    words = ["Here is ", "the picture!"]

    async def select(req, token):
        pick = choose(*(p.number for p in req.reply_image_candidates), text="".join(words))
        return ModelTurn(usage={}, **pick)

    from .host_helpers import enable
    from .test_web_sharing import register_web_models

    replace = disable.startswith("replace")
    a, channel, model = await setup(
        tmp_path, monkeypatch, read_page(2 if disable == "replace_two" else 3), select
    )
    await register_web_models(a, model, tmp_path)
    features = channel.features().model_copy(update={"max_images_per_message": 1})
    channel.features = lambda: features
    delivery = a.kernel.delivery
    behavior, send, grant = a.host.behavior, channel.send, Selection.grant
    begin = delivery._begin_attempt
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    reached, release = loop.create_future(), threading.Event()
    calls, grants = [], []

    async def split(cid, phase, value, **kwargs):
        if phase == "after_generation" and value.parts and value.parts[0].text == "".join(words):
            parts = [TextPart(text=word) for word in words]
            return value.model_copy(update={"form": "split", "parts": parts})
        return await behavior(cid, phase, value, **kwargs)

    def boundary(key, *args):
        row = a.ledger.get("intent", key)
        if not row.get("split") or row["split"]["index"] or release.is_set():
            return begin(key, *args)
        assert threading.get_ident() != loop_thread
        if disable == "after":
            result = begin(key, *args)
            row = a.ledger.get("intent", key)
        state = row["status"], row["attempts"], delivery.group_started(row)
        loop.call_soon_threadsafe(reached.set_result, state)
        assert release.wait(PROCESS_WAIT_TIMEOUT)
        return result if disable == "after" else begin(key, *args)

    def capture(selection, intent, token):
        grants.append(intent.intent_id)
        return grant(selection, intent, token)

    async def deliver(intent, token):
        calls.append(intent.parts[0].type)
        return await send(intent, token)

    monkeypatch.setattr(a.host, "behavior", split)
    monkeypatch.setattr(delivery, "_begin_attempt", boundary)
    monkeypatch.setattr(Selection, "grant", capture)
    monkeypatch.setattr(channel, "send", deliver)
    try:
        trace = await a.receive(event(a))
        worker = a.kernel.queued[trace]
        done, _ = await asyncio.wait(
            {reached, worker}, timeout=PROCESS_WAIT_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
        )
        assert reached in done
        assert reached.result() == (
            ("sending", 1, True) if disable == "after" else ("pending", 0, False)
        )
        assert a.host.is_active(a.cid, "web-tools")
        old = a.host.runtimes[a.cid, "web-tools"]
        if disable != "never":
            plan = a.host.plan_disable(a.cid, "web-tools")
            outcome = await a.host.apply(plan.plan_id)
            assert outcome["stopped"] == ["web-tools"]
            assert not a.host.is_active(a.cid, "web-tools")
            if replace:
                assert await enable(a.host, "web-tools") is not old
                assert a.host.manifests["picture-model-0"].data["requires"]["sdk"] == ">=0.43,<1"
        assert not calls and not grants
        release.set()
        await worker
        rows = await run_sync(a.ledger, a.ledger.intents, trace)
        text_rows = [r for r in rows if r.get("split")]
        expected = [] if disable == "before" or replace else words
        assert [p.text for msg in channel.sent for p in msg.parts if p.type == "text"] == expected
        assert [(r["status"], r["attempts"]) for r in text_rows] == (
            [("sent", 1)] * 2 if expected else [("failed", 0)] * 2
        )
        assert calls == ["text"] * len(expected) + ["image"] * int(disable == "never")
        assert len(photos(channel)) == len(grants) == int(disable == "never")
        if replace:
            assert sum(bool(r.get("web_image_sources")) for r in rows) == (
                2 if disable == "replace_two" else 1
            )
            model.turns.extend([read_page(3), select])
            await a.receive(event(a))
            await a.drain()
            assert calls == ["text", "text", "image"]
            assert len(photos(channel)) == len(grants) == 1
    finally:
        release.set()
        await a.drain()
        await a.host.close()


@pytest.mark.parametrize(
    "order", ["pause", "resume", "both", "committed", "write_failed", "cancel_writer"]
)
async def test_caption_and_pause_with_backup_coordination(
    tmp_path, monkeypatch, owned_agent, order
):
    from clytie.agent import proactive_pause
    from clytie.backup.coordination import companion_coordinator

    from .test_web_sharing import register_web_models

    a, channel, model = await setup(
        tmp_path,
        monkeypatch,
        read_page(3),
        choose(1, text="Two words"),
        proactive={"tools": {"read_url": {"daily": 2}}},
    )
    await register_web_models(a, model, tmp_path)
    coord = companion_coordinator(tmp_path, a.cid, a.clock)
    await run_sync(a.ledger, lambda: setattr(a.ledger._resolve(), "coordination", coord))
    original = a.host.behavior
    persist = OwnedFinalization.persist
    delivery = a.kernel.delivery
    seen = []
    grants = []
    grant = Selection.grant

    async def split(cid, phase, value, **kw):
        if phase == "after_generation" and value.parts and value.parts[0].text == "Two words":
            return value.model_copy(
                update={"form": "split", "parts": [TextPart(text="Two "), TextPart(text="words")]}
            )
        return await original(cid, phase, value, **kw)

    def capture(selection, intent, token):
        grants.append(intent.intent_id)
        return grant(selection, intent, token)

    async def switch():
        if order == "write_failed":
            with monkeypatch.context() as patch:

                def fail(*args, **kwargs):
                    raise OSError("unavailable")

                patch.setattr(proactive_pause, "atomic_write", fail)
                with pytest.raises(OSError, match="unavailable"):
                    await a.proactive_pause.set(True)
        elif order == "cancel_writer":
            with monkeypatch.context() as patch:
                write = a.proactive_pause._set
                entered, release = asyncio.Event(), threading.Event()
                loop = asyncio.get_running_loop()

                def wait(*args):
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(PROCESS_WAIT_TIMEOUT)
                    return write(*args)

                patch.setattr(a.proactive_pause, "_set", wait)
                task = asyncio.create_task(a.proactive_pause.set(True))
                try:
                    await entered.wait()
                    task.cancel()
                finally:
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert (await a.proactive_pause.status())["paused"]
            await a.proactive_pause.set(False)
        elif order == "both":
            plan = a.host.plan_disable(a.cid, "web-tools")
            stopped, paused = await asyncio.gather(
                a.host.apply(plan.plan_id), a.proactive_pause.set(True)
            )
            assert stopped["stopped"] == ["web-tools"] and paused["paused"]
        else:
            assert (await a.proactive_pause.set(True))["paused"]
            if order == "resume":
                assert not (await a.proactive_pause.set(False))["paused"]

    async def at_owner(owner, fn, *args, **kwargs):
        if fn == delivery._begin_attempt and not seen:
            # Pause outside the shared backup lock, on either side of the owner command.
            if order == "committed":
                result = await persist(owner, fn, *args, **kwargs)
            row = await owner.read(a.ledger.get, "intent", args[0])
            assert row["split"]["index"] == 0
            seen.append((row["attempts"], delivery.group_started(row)))
            await switch()
            if order == "committed":
                return result
        return await persist(owner, fn, *args, **kwargs)

    monkeypatch.setattr(OwnedFinalization, "persist", at_owner)
    monkeypatch.setattr(a.host, "behavior", split)
    monkeypatch.setattr(Selection, "grant", capture)
    try:
        trace = (
            await a.submit("owner_private", topic="scenery", reason="fixture", tools=True)
        ).trace_id
        await a.drain()
        rows = await run_sync(a.ledger, a.ledger.intents, trace)
        started = order == "committed"
        assert seen == [(int(started), started)]
        assert [(r["status"], r["attempts"]) for r in rows if r.get("split")] == (
            [("sent", 1)] * 2 if started else [("failed", 0)] * 2
        )
        assert not grants and not photos(channel)
        assert len(channel.sent) == 2 * int(started)
        assert a.ledger._owner.status()["finalizers"] == 0
        if order in ("cancel_writer", "write_failed", "resume"):
            assert await a.proactive_pause.unpaused_revision() is not None
    finally:
        await a.host.close()


@pytest.mark.parametrize(
    "point,second,picture,started",
    [
        ("pending", 9, True, True),
        ("pending", 10, True, False),
        ("pending", 11, True, False),
        ("pending", 10, False, False),
        ("written", 10, True, False),
        ("decided", 10, True, True),
    ],
)
async def test_first_text_commit_deadline(
    tmp_path, monkeypatch, owned_agent, point, second, picture, started
):
    from clytie.kernel.ledger import Ledger
    from clytie.storage.owner import Command

    from .test_web_sharing import register_web_models

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3, image_task=True),
        choose(*([1] if picture else []), text="Two words"),
        tasks={"default_deadline_seconds": 10},
    )
    await register_web_models(a, m, tmp_path)
    delivery = a.kernel.delivery
    get, put, begin = Ledger.get, Ledger.put, Ledger.begin_attempt
    commit = Command.begin_commit
    split = a.host.behavior
    grant = Selection.grant
    current = threading.local()
    calls, grants, observed = [], [], []
    send = c.send

    async def two(cid, phase, value, **kw):
        if phase == "after_generation" and value.parts and value.parts[0].text == "Two words":
            return value.model_copy(
                update={"form": "split", "parts": [TextPart(text="Two "), TextPart(text="words")]}
            )
        return await split(cid, phase, value, **kw)

    def capture(selection, intent, token):
        grants.append(intent.intent_id)
        return grant(selection, intent, token)

    async def sent(intent, token):
        calls.append(intent.split.index if intent.split else intent.parts[0].type)
        return await send(intent, token)

    def first(db, key, *args, **kw):
        row = get(db, "intent", key)
        if row.get("split") and not row["split"]["index"]:
            # A previous commit in this command must not bypass the attempt check.
            with db.transaction():
                db.audit("fixture")
            current.intent = key
            if point == "decided":
                db.clock.advance(9.999)
        try:
            return begin(db, key, *args, **kw)
        finally:
            current.intent = None

    def advance(db, stage):
        if point != stage or not getattr(current, "intent", None) or observed:
            return
        row = get(db, "intent", current.intent)
        assert db.db.in_transaction and not delivery.group_started(row)
        observed.append((row["status"], row["attempts"]))
        db.clock.advance(0.002 if point == "decided" else second)

    def lookup(db, table, key):
        row = get(db, table, key)
        if table == "intent" and key == getattr(current, "intent", None):
            advance(db, "pending")
        return row

    def write(db, table, key, row):
        put(db, table, key, row)
        if table == "attempt":
            advance(db, "written")

    def decide(cmd, *args, **kw):
        commit(cmd, *args, **kw)
        if getattr(current, "intent", None):
            advance(a.ledger._resolve(), "decided")

    monkeypatch.setattr(a.host, "behavior", two)
    monkeypatch.setattr(Selection, "grant", capture)
    monkeypatch.setattr(c, "send", sent)
    monkeypatch.setattr(Ledger, "get", lookup)
    monkeypatch.setattr(Ledger, "put", write)
    monkeypatch.setattr(Ledger, "begin_attempt", first)
    monkeypatch.setattr(Command, "begin_commit", decide)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        rows = await run_sync(a.ledger, a.ledger.intents, trace)
        texts = [r for r in rows if r.get("split")]
        attempts = await run_sync(a.ledger, a.ledger.rows, "attempt")
        assert observed == [("pending", 0) if point == "pending" else ("sending", 1)]
        assert [(r["attempts"], delivery.group_started(r)) for r in texts] == [
            (int(started), started)
        ] * 2
        assert [
            t["receipt"]["status"]
            for t in attempts
            if t["intent_id"] in {r["intent_id"] for r in texts}
        ] == ["sent"] * (2 * started)
        assert calls == [0, 1] * started + ["image"] * (second == 9)
        assert len(grants) == len(photos(c)) == int(second == 9)
        assert a.ledger._owner.status()["finalizers"] == 0
    finally:
        await a.host.close()
