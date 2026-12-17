"""The operation budget is separate from the retention of the source image."""

import re
from datetime import datetime

import pytest

from clytie.agent import image_inputs
from clytie.agent.routing import error
from clytie.agent.web_sharing import Sharing
from clytie.assets import store
from clytie.kernel.delivery import OwnedFinalization
from clytie.plugin_host.invocations import Frame
from clytie.sdk.types import ImagePart, ModelTurn, ToolResult

from .test_agent import event, finish
from .test_agent_materials import ARTICLE, context_text, tool_round
from .test_agent_placeholders import with_parts
from .test_tool_image_inputs import assembled, tool_turn
from .test_web_image_context import start_web_reader
from .test_web_image_revocation import web_number
from .test_web_sharing import choose, enable_structured_model, read_page, run, setup


def advance_at_read(a, trace, when):
    record = a.ledger.get("record", trace)
    assert (datetime.fromisoformat(record["deadline"]) - a.clock.now()).total_seconds() == 10
    token = a.kernel.tokens[trace]
    assert not token.cancelled
    if when == "cancel":
        token.cancel("cancelled")
    else:
        a.clock.advance(when)
        assert not token.cancelled


@pytest.mark.parametrize("attempt", ["first", "retry", "fallback"])
@pytest.mark.parametrize("when", [9, 10, 11, "cancel"])
async def test_model_grant_at_execution_limit(tmp_path, monkeypatch, attempt, when):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3, image_task=True),
        tasks={"default_deadline_seconds": 10},
        model_outage={"retry_backoff_seconds": [0] if attempt == "retry" else []},
    )
    if attempt == "fallback":
        a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
        a.routing.chain("chat")
        a.routing.image_replies.add(a.routing.chains["model"][1][0])
    reads, grants, observed = [], [], []
    read, access, invoke = OwnedFinalization.read, store.model_image_access, a.host.invoke
    count = 1 if attempt == "first" else 2

    async def delayed(owner, fn, *args, **kwargs):
        result = await read(owner, fn, *args, **kwargs)
        if getattr(fn, "__func__", None) is Sharing.readable:
            assert result
            reads.append(fn.__self__.trace)
            if len(reads) == count:
                advance_at_read(a, reads[-1], when)
        return result

    def grant(cid, pid, refs, **kwargs):
        if refs:
            grants.append((pid, list(refs)))
        return access(cid, pid, refs, **kwargs)

    async def observe(req, cancel):
        pid, refs = grants[-1]
        pixels = [part.asset for msg in req.messages for part in msg.parts if part.type == "image"]
        data = await a.host.asset_store.bind(a.cid, pid).read(refs[0].asset_id)
        observed.append((pid, pixels == refs, bool(data), cancel.cancelled))
        if count == 2 and len(observed) == 1:
            return error("transient")
        return ModelTurn(usage={}, **choose(text="fixture"))

    async def fallback(cid, pid, point, key, *args, **kwargs):
        if point == "model" and pid == "fallback":
            return await observe(*args)
        return await invoke(cid, pid, point, key, *args, **kwargs)

    monkeypatch.setattr(OwnedFinalization, "read", delayed)
    monkeypatch.setattr(store, "model_image_access", grant)
    monkeypatch.setattr(a.host, "invoke", fallback)
    m.turns.extend([observe, observe])
    try:
        await run(a)
        assert len(reads) == count
        expected = ["fake-model"] * (count - 1)
        if when == 9:
            expected.append("fallback" if attempt == "fallback" else "fake-model")
        assert ([pid for pid, _ in grants], observed) == (
            expected,
            [(p, True, True, False) for p in expected],
        )
        assert len(m.requests) == 1 + expected.count("fake-model")
        if when == 9:
            assert len(c.sent) == 1
    finally:
        await finish(a)


@pytest.mark.parametrize("when", [9, 10, 11, "cancel"])
async def test_v3_grants_at_execution_limit(tmp_path, monkeypatch, when):
    a, m, caller, _ = await assembled(tmp_path)
    try:
        picture = await start_web_reader(a, monkeypatch)
        enable_structured_model(a, monkeypatch)
        a.features = a.features.model_copy(update={"supports_image_reply": True})
        a.config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
        a.kernel.config["tasks"] = {"default_deadline_seconds": 10}
        read, grant, prepare = image_inputs.run_sync, Frame.grant, caller.prepare
        batches, aliases, prepared, executed = [], [], [], []

        async def select(req, cancel):
            ordinary = int(re.search(r"\[图片 #(\d+)", context_text(req))[1])
            return ModelTurn(usage={}, **tool_turn([ordinary, web_number(req)]))

        async def delayed(ledger, fn, selected):
            result = await read(ledger, fn, selected)
            batches.append([bool(s.web_host) for _, s in selected])
            advance_at_read(a, a.ledger.rows("record")[0]["trace_id"], when)
            return result

        def capture(frame, item):
            alias = grant(frame, item)
            aliases.append(alias)
            return alias

        async def observe(call, inv):
            prepared.append([await caller.ctx.assets.read(ref.asset_id) for ref in inv.images])
            return await prepare(call, inv)

        async def execute(plan, inv, cancel):
            executed.append(True)
            return ToolResult(call_id=plan.data["call_id"], status="ok", content="ok", data={})

        monkeypatch.setattr(image_inputs, "run_sync", delayed)
        monkeypatch.setattr(Frame, "grant", capture)
        caller.prepare, caller.run_tool = observe, execute
        m.turns.extend(
            [
                tool_round("read_url", {"url": ARTICLE["url"], "image_task": True}),
                select,
                choose(text="fixture"),
            ]
        )
        incoming = event(a)
        await a.receive(with_parts(incoming, [*incoming.message.parts, ImagePart(raw_ref="blue")]))
        await a.drain()
        assert batches == [[False, True]]
        assert (len(aliases), len(prepared), len(executed)) == (
            (2, 1, 1) if when == 9 else (0, 0, 0)
        )
        if when == 9:
            assert prepared[0][0] != picture and prepared[0][1] == picture
        for alias in aliases:
            with pytest.raises(KeyError):
                await caller.ctx.assets.read(alias.asset_id)
    finally:
        await finish(a)
