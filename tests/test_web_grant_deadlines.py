"""The operation budget is separate from the retention of the source image."""

import re
from datetime import datetime

import pytest

from clytie.agent import image_inputs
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
@pytest.mark.parametrize("when", [9, 10, 11, "cancel", "notified", "superseded"])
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
    read, access = OwnedFinalization.read, store.model_image_access
    parents, children = [], []
    prefixes = []

    def emitted(request, conversation, snapshot, result, retry, backend):
        prefixes.append((backend, result.finish if result else None))

    monkeypatch.setattr(a.prefix_trace, "record", emitted)
    invoke_model = a._invoke_model

    async def watch_token(method, *args, **kwargs):
        if method == "generate":
            children.append(args[1])
        return await invoke_model(method, *args, **kwargs)

    monkeypatch.setattr(a, "_invoke_model", watch_token)
    count = 1 if attempt == "first" else 2

    async def delayed(owner, fn, *args, **kwargs):
        result = await read(owner, fn, *args, **kwargs)
        if getattr(fn, "__func__", None) is Sharing.readable:
            assert result
            reads.append(fn.__self__.trace)
            if len(reads) == count:
                parents.append(a.kernel.tokens[reads[-1]])
                if when == "superseded":
                    parents[0].cancel("superseded")
                    a.clock.advance(10)
                elif when == "notified":
                    advance_at_read(a, reads[-1], 10)
                    await children[-1].wait()
                else:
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
            return ModelTurn(
                finish="error",
                usage={"input_tokens": 14, "output_tokens": 4},
                error={"code": "transient", "message": ""},
            )
        return ModelTurn(usage={}, **choose(text="fixture"))

    monkeypatch.setattr(OwnedFinalization, "read", delayed)
    monkeypatch.setattr(store, "model_image_access", grant)
    if attempt == "fallback":
        from .test_web_sharing import register_picture_fallback

        await register_picture_fallback(a, tmp_path, monkeypatch, observe)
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
        record = a.ledger.get("record", reads[-1])
        events = [r for r in a.ledger.rows("audit") if r.get("trace_id") == reads[-1]]
        usage = [r for r in events if r["kind"] == "model.usage"]
        assert not [r for r in events if r["kind"] == "model.late_result"]
        assert len([r for r in events if r["kind"] == "model.retry"]) == int(
            attempt == "retry" and when == 9
        )
        assert (
            record["model_calls"]
            == len(usage)
            == 1 + int(bool(expected)) + int(attempt == "retry" and when == 9)
        )
        assert prefixes == [(r["backend"], r["finish"]) for r in usage]
        assert usage[0]["finish"] == "tool_calls"
        assert all(r["timing"] == "on_time" for r in usage)
        if attempt == "retry" or (attempt == "fallback" and when != 9):
            primary = usage[1]
            assert (primary["plugin"], primary["backend"], primary["fallback_from"]) == (
                "fake-model",
                "model",
                [],
            )
            assert (
                primary["finish"],
                primary["input_tokens"],
                primary["output_tokens"],
                primary["duration_ms"],
            ) == ("error", 14, 4, 0)
        if when == 9:
            assert len(c.sent) == 1
            last = usage[-1]
            assert (last["finish"], last["plugin"], last["duration_ms"]) == (
                "stop",
                expected[-1],
                0,
            )
            assert last["backend"] == ("model:2" if attempt == "fallback" else "model")
            assert last["fallback_from"] == (
                [{"backend": "model", "code": "transient"}] if attempt == "fallback" else []
            )
        else:
            reason = {"cancel": "cancelled", "superseded": "superseded"}.get(when, "deadline")
            assert parents[0].reason == children[-1].reason == reason
    finally:
        await finish(a)


@pytest.mark.parametrize("outcome", ["cancelled", "late", "exception"])
async def test_dispatched_web_request_accounting(tmp_path, monkeypatch, outcome):
    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(3, image_task=True), tasks={"default_deadline_seconds": 10}
    )
    tokens = []

    async def provider(req, cancel):
        tokens.append(a.kernel.tokens[req.trace_id])
        assert req.reply_image_candidates
        a.clock.advance(1)
        if outcome == "exception":
            raise ValueError("synthetic")
        if outcome == "late":
            tokens[0].cancel("superseded")
            assert cancel.cancelled
        return ModelTurn(finish="cancelled", usage={"input_tokens": 17, "output_tokens": 2})

    m.turns.append(provider)
    try:
        await run(a)
        assert len(m.requests) == 2
        # A raised exception still gets the existing private failure notice.
        assert len(c.sent) == int(outcome == "exception")
        assert all(p.type == "text" for item in c.sent for p in item.parts)
        assert a.ledger.get("record", m.requests[-1].trace_id)["model_calls"] == 2
        rows = a.ledger.rows("audit")
        usage = [r for r in rows if r["kind"] == "model.usage"]
        assert len([r for r in rows if r["kind"] == "model.late_result"]) == int(outcome == "late")
        assert len(usage) == (1 if outcome == "exception" else 2)
        if outcome != "exception":
            result = usage[-1]
            assert (
                result["input_tokens"],
                result["output_tokens"],
                result["finish"],
                result["duration_ms"],
            ) == (17, 2, "cancelled", 1000)
            assert result["timing"] == ("late" if outcome == "late" else "on_time")
            assert tokens[0].reason == ("superseded" if outcome == "late" else "model_cancelled")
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


@pytest.mark.parametrize(
    "action", ["return", "stop", "queued_stop", "third", "raise", "permission", "deadline"]
)
async def test_registered_web_fallback_dispatch(tmp_path, monkeypatch, action):
    from clytie.plugin_host import invocations

    from .test_web_sharing import register_web_models

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3, image_task=True),
        tasks={"default_deadline_seconds": 10},
        model_outage={"retry_backoff_seconds": []},
    )
    backends = await register_web_models(
        a, m, tmp_path, 3 if action in ("third", "permission", "deadline") else 2
    )
    calls, images, reads, prefixes, lookups = [], [], [], [], []
    access, read, dispatch = store.model_image_access, OwnedFinalization.read, invocations.dispatch

    def observe_grant(cid, pid, refs, **kw):
        if refs and pid.startswith("picture-model-"):
            images.append(pid)
        return access(cid, pid, refs, **kw)

    async def provider(index, request, cancel):
        calls.append(index)
        reader = a.host.asset_store.bind(a.cid, f"picture-model-{index}")
        asset = next(p.asset for msg in request.messages for p in msg.parts if p.type == "image")
        reads.append(len(await reader.read(asset.asset_id)))
        if index == 0:
            a.clock.advance(1)
            return ModelTurn(
                finish="error",
                error={"code": "transient", "message": ""},
                usage={"input_tokens": 14, "output_tokens": 4},
            )
        if action == "raise":
            raise RuntimeError("synthetic fault")
        return ModelTurn(usage={"input_tokens": 7}, **choose(1))

    async def prepare(owner, fn, *args, **kw):
        result = await read(owner, fn, *args, **kw)
        if getattr(fn, "__func__", None) is Sharing.readable:
            lookups.append(fn.__self__.trace)
            if len(lookups) == 2:
                a.clock.advance(2)
                if action == "stop":
                    plan = a.host.plan_disable(a.cid, "picture-model-1")
                    outcome = await a.host.apply(plan.plan_id)
                    assert outcome["stopped"] == ["picture-model-1"]
        return result

    async def queued(host, runtime, reg, point, *args, **kwargs):
        if point == "model" and reg.key == "model:2":
            if action in ("queued_stop", "third"):
                runtime.model_lifetime.cancel("plugin_disabled")
            elif action == "permission":
                a.admission.conversations.pop("owner_private")
            elif action == "deadline":
                a.clock.advance(7)
        return await dispatch(host, runtime, reg, point, *args, **kwargs)

    from functools import partial

    m.turns.append(partial(provider, 0))
    for i, backend in enumerate(backends, 1):
        backend.generate = partial(provider, i)
    monkeypatch.setattr(OwnedFinalization, "read", prepare)
    monkeypatch.setattr(store, "model_image_access", observe_grant)
    monkeypatch.setattr(invocations, "dispatch", queued)
    monkeypatch.setattr(a.prefix_trace, "record", lambda *args: prefixes.append(args[-1]))
    try:
        await run(a)
        expected = [0, 2] if action == "third" else [0, 1] if action in ("return", "raise") else [0]
        assert calls == expected
        assert images == [f"picture-model-{i}" for i in expected]
        assert len(reads) == len(calls) and all(reads)
        assert prefixes == ["model", {0: "model", 1: "model:2", 2: "model:3"}[expected[-1]]]
        record = a.ledger.get("record", lookups[0])
        assert record["model_calls"] == 2
        audits = a.ledger.rows("audit")
        assert not [r for r in audits if r["kind"] in ("model.retry", "model.late_result")]
        usage = [r for r in audits if r["kind"] == "model.usage"]
        if action == "raise":
            assert len(usage) == 1
            return
        assert len(usage) == 2
        last = usage[-1]
        assert (last["backend"], last["plugin"], last["duration_ms"], last["timing"]) == (
            prefixes[-1],
            images[-1],
            1000,
            "on_time",
        )
        if expected == [0]:
            assert (last["input_tokens"], last["output_tokens"], last["fallback_from"]) == (
                14,
                4,
                [],
            )
        else:
            assert last["input_tokens"] == 7
            assert last["fallback_from"] == [{"backend": "model", "code": "transient"}] + (
                [{"backend": "model:2", "code": "disabled"}] if action == "third" else []
            )
    finally:
        await finish(a)


@pytest.mark.parametrize("hosted", [False, True])
async def test_model_grant_is_per_execution_and_revoked_in_children(tmp_path, monkeypatch, hosted):
    import asyncio

    from .test_web_sharing import register_web_models

    # GIF normalization creates a distinct, restricted material asset. A
    # byte-identical public plugin product needs no temporary grant.
    a, c, m = await setup(tmp_path, monkeypatch, read_page(3), formats=("GIF", False))
    if hosted:
        await register_web_models(a, m, tmp_path)
    pid = a.config["model"]["plugin"]
    assets = a.host.asset_store.bind(a.cid, pid)
    active = asyncio.Event()
    completed = asyncio.Event()
    issued = []
    observed = []

    async def inspect(label, asset):
        try:
            await assets.read(asset.asset_id)
        except KeyError:
            observed.append((label, False))
        else:
            observed.append((label, True))

    async def model(req, cancel):
        image = next(p.asset for msg in req.messages for p in msg.parts if p.type == "image")
        issued.append(image)
        await inspect("before", image)

        async def child():
            await cancel.wait()
            await inspect("child", image)

        task = asyncio.create_task(child())
        active.set()
        await cancel.wait()
        await inspect("cancelled", image)
        await task
        completed.set()
        return ModelTurn(finish="cancelled", usage={})

    m.turns.append(model)
    try:
        trace = await a.receive(event(a))
        await active.wait()
        catalog = a.host.asset_store
        assert catalog.resolve(
            catalog.snapshot(), a.cid, issued[0].asset_id
        ).registration.restricted
        # This second execution has its own authorization. An identifier
        # copied from a previous request alone is insufficient.
        from clytie.assets.policy import current

        (source,) = a.ledger.rows("invocation")

        def independent(aid):
            return current(a).active(source, a.clock.now()) and any(
                r["asset_id"] == aid for r in source["result"]["material"]["images"]
            )

        with store.model_image_access(a.cid, pid, issued, web_valid=independent):
            a.kernel.tokens[trace].cancel("superseded")
            await completed.wait()
            await inspect("independent", issued[0])
        await a.drain()
        await inspect("outside", issued[0])
        assert sorted(observed) == [
            ("before", True),
            ("cancelled", False),
            ("child", False),
            ("independent", True),
            ("outside", False),
        ]
        assert not c.sent
    finally:
        await finish(a)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("direct", 2),
        ("retry", 3),
        ("plain", 2),
        ("disabled", 2),
        ("provenance", 1),
        ("cooperative", 2),
        ("fallback", 2),
        ("storage", 2),
    ],
)
async def test_chat_call_budget_without_task_deadline(tmp_path, monkeypatch, mode, expected):
    import asyncio

    from .test_web_sharing import register_web_models

    retry = mode in {"retry", "plain"}
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        enabled=mode != "disabled",
        agent={"model_call_seconds": 10},
        model_outage={"retry_backoff_seconds": [1] if retry else []},
    )
    spare = None
    if mode == "fallback":
        (spare,) = await register_web_models(a, m, tmp_path, 2)
    read, persist, access = (
        OwnedFinalization.read,
        OwnedFinalization.persist,
        store.model_image_access,
    )
    ready, backoff = asyncio.Event(), asyncio.Event()
    tokens = []
    parents = []
    grants = []
    prefixes = []
    prepared = []

    async def fail(request, cancel):
        backoff.set()
        return ModelTurn(
            finish="error",
            usage={"input_tokens": 14, "output_tokens": 4},
            error={"code": "transient", "message": ""},
        )

    async def wait(request, cancel):
        tokens.append(cancel)
        if mode == "storage":
            a.clock.advance(1)
            return ModelTurn(usage={"output_tokens": 5}, **choose(text="fixture"))
        if mode == "cooperative":
            a.clock.advance(10)
        else:
            ready.set()
            await cancel.wait()
        return ModelTurn(finish="cancelled", usage={"input_tokens": 6})

    async def lookup(owner, fn, *args, **kwargs):
        answer = await read(owner, fn, *args, **kwargs)
        if getattr(fn, "__func__", None) is Sharing.readable:
            prepared.append(answer)
            if mode == "provenance" or mode == "fallback" and len(prepared) == 2:
                a.clock.advance(10)
        return answer

    async def store_late(owner, fn, *args, **kw):
        if (
            mode == "storage"
            and getattr(fn, "__name__", None) == "audit_on_time_model_result"
            and tokens
        ):
            a.clock.advance(11)
        return await persist(owner, fn, *args, **kw)

    def capture(cid, pid, refs, **kw):
        if refs:
            grants.append(pid)
        return access(cid, pid, refs, **kw)

    call = a._model_attempt

    async def track(request, conversation, token, *args, **kw):
        parents.append(token)
        return await call(request, conversation, token, *args, **kw)

    monkeypatch.setattr(a, "_model_attempt", track)
    monkeypatch.setattr(a.prefix_trace, "record", lambda *args: prefixes.append(args[-1]))
    monkeypatch.setattr(OwnedFinalization, "read", lookup)
    monkeypatch.setattr(OwnedFinalization, "persist", store_late)
    monkeypatch.setattr(store, "model_image_access", capture)
    if mode != "plain":
        m.turns.append(read_page(3))
    if retry or spare:
        m.turns.append(fail)
    if not spare:
        m.turns.append(wait)
    try:
        trace = await a.receive(event(a))
        if retry:
            await backoff.wait()
            await a.clock.drain(100)
            a.clock.advance(1)
        if mode in {"direct", "retry", "plain", "disabled"}:
            await ready.wait()
            a.clock.advance(9 if retry else 10)
        await a.drain()
        row = a.ledger.get("record", trace)
        assert not row["cancelled"] and row["deadline"] is None
        assert all(not token.cancelled for token in parents)
        assert len(c.sent) == 1 and not a.model_outage.status()
        assert len(m.requests) == row["model_calls"] == len(prefixes) == expected
        assert len(a.ledger.rows("invocation")) == int(mode != "plain")
        assert len(grants) == (0 if mode == "plain" else expected - 1)
        audit = a.ledger.rows("audit")
        assert sum(e["kind"] == "model.retry" for e in audit) == int(retry)
        usage = [e for e in audit if e["kind"] == "model.usage"]
        if mode == "storage":
            assert row["exec_status"] == "ok"
            assert len(usage) == 2
            assert (usage[-1]["timing"], usage[-1]["duration_ms"], usage[-1]["output_tokens"]) == (
                "on_time",
                1000,
                5,
            )
        else:
            assert (row["exec_status"], row["error"]["code"]) == ("error", "model_error")
            if mode == "fallback":
                assert not spare.requests and len(usage) == 2
                assert (
                    usage[-1]["timing"],
                    usage[-1]["input_tokens"],
                    usage[-1]["duration_ms"],
                ) == ("on_time", 14, 0)
            if mode == "provenance":
                assert not tokens and len(usage) == 1
            if mode in {"direct", "disabled", "cooperative"}:
                assert tokens[0].reason == "deadline"
                assert [u["timing"] for u in usage] == ["on_time", "late"]
                assert sum(r["kind"] == "model.late_result" for r in audit) == 1
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "case",
    [
        "host",
        "host_cleanup",
        "direct_error",
        "direct",
        "fallback",
        "retry",
        "read_only",
        "cancelled",
        "direct_cancelled",
        "superseded",
        "user_cancel",
        "task",
        "boundary",
        "late",
    ],
)
async def test_web_turn_return_before_waiter_resumes(tmp_path, monkeypatch, case):
    import asyncio

    from .test_web_sharing import photos, register_web_models

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3, **({"image_task": True} if case == "task" else {})),
        enabled=case != "read_only",
        agent={"model_call_seconds": 10},
        tasks={"default_deadline_seconds": 10},
        model_outage={"retry_backoff_seconds": [0] if case == "retry" else []},
    )
    spare = []
    if not case.startswith("direct"):
        spare = await register_web_models(a, m, tmp_path, 2 if case == "fallback" else 1)
    observed = []
    if case == "host_cleanup":
        invoke = a.host.invoke

        async def delayed(*args, **kwargs):
            result = await invoke(*args, **kwargs)
            if kwargs.get("model_entry") and observed:
                await a.clock.drain(10)
            return result

        monkeypatch.setattr(a.host, "invoke", delayed)
    cancelled = case.endswith("cancelled")
    elapsed = {"boundary": 10, "late": 11}.get(case, 9.999)

    async def complete(request, token):
        parent = a.kernel.tokens[request.trace_id]
        observed.append((parent, token))
        a.clock.advance(elapsed)
        # Return from generate before advancing the clock past the budget.
        loop = asyncio.get_running_loop()
        if case in ("superseded", "user_cancel"):
            loop.call_soon(parent.cancel, "superseded" if case == "superseded" else "cancelled")
        loop.call_soon(a.clock.advance, 0.002)
        if case == "direct_error":
            return ModelTurn(
                finish="error",
                usage={"output_tokens": 11},
                error={"code": "model_error", "message": ""},
            )
        if cancelled:
            return ModelTurn(finish="cancelled", usage={"output_tokens": 11})
        numbers = [] if case == "read_only" else [1]
        return ModelTurn(usage={"output_tokens": 11}, **choose(*numbers, text="sample caption"))

    if case in ("fallback", "retry"):
        m.turns.append(dict(finish="error", error={"code": "transient", "message": ""}))
    if spare:
        spare[0].generate = complete
    else:
        m.turns.append(complete)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        ((parent, child),) = observed
        row = a.ledger.get("record", trace)
        audit = a.ledger.rows("audit")
        usage = [item for item in audit if item["kind"] == "model.usage"]
        assert len(usage) == row["model_calls"] == 2 + int(case == "retry")
        assert usage[-1]["backend"] == ("model:2" if spare else "model")
        assert usage[-1]["output_tokens"] == 11
        assert usage[-1]["duration_ms"] == round(1000 * elapsed)
        assert usage[-1]["timing"] == ("late" if elapsed >= 10 else "on_time")
        assert sum(item["kind"] == "model.late_result" for item in audit) == int(elapsed >= 10)
        if elapsed >= 10:
            assert child.reason == "deadline" and parent.reason is None
            assert row["error"]["code"] == "model_error"
            assert len(c.sent) == 1 and not photos(c)
        elif case == "direct_error":
            assert parent.reason is child.reason is None
            assert row["error"]["code"] == "model_error"
            assert not photos(c)
        elif case in ("task", "superseded", "user_cancel") or cancelled:
            expected = {"task": "deadline", "superseded": "superseded", "user_cancel": "cancelled"}
            assert parent.reason == expected.get(case, "model_cancelled")
            assert not photos(c)
            assert not c.sent
        else:
            assert row["exec_status"] == "ok"
            assert parent.reason is child.reason is None
            assert [p.text for msg in c.sent for p in msg.parts if p.type == "text"] == [
                "sample caption"
            ]
            assert len(photos(c)) == int(case != "read_only")
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "mode", ["failed", "direct", "unavailable", "returned", "both", "chain", "skip"]
)
async def test_web_execution_intervals(tmp_path, monkeypatch, mode):
    from functools import partial

    from clytie.plugin_host import invocations
    from clytie.sdk import PluginUnavailable

    from .test_web_sharing import photos, register_web_models

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3),
        agent={"model_call_seconds": 30},
        model_outage={"retry_backoff_seconds": []},
    )
    count = 3 if mode in ("chain", "skip") else 2
    spares = await register_web_models(a, m, tmp_path, count)
    if mode == "direct":
        a.model_registration = None
        a.model = m

    calls, preparation, queue = [], [], []
    read, dispatch = OwnedFinalization.read, invocations.dispatch

    async def prepare(owner, fn, *args, **kw):
        answer = await read(owner, fn, *args, **kw)
        if getattr(fn, "__func__", None) is Sharing.readable:
            preparation.append(fn.__self__.trace)
            a.clock.advance(2)
        return answer

    async def queued(host, runtime, reg, point, *args, **kwargs):
        if point == "model" and reg.key in ("model:2", "model:3"):
            queue.append(reg.key)
            a.clock.advance(1)
            if mode == "skip" and reg.key == "model:2":
                runtime.model_lifetime.cancel("plugin_disabled")
        return await dispatch(host, runtime, reg, point, *args, **kwargs)

    async def generate(index, request, cancel):
        calls.append(index)
        a.clock.advance((3, 0.75, 0.25)[index])
        if index == 0 and mode == "returned":
            return ModelTurn(finish="error", usage={}, error={"code": "model_error", "message": ""})
        if index == 0 and mode in ("unavailable", "direct"):
            raise PluginUnavailable("unavailable")
        if index == 0 or mode == "both" or (mode == "chain" and index == 1):
            raise RuntimeError("synthetic interruption")
        return ModelTurn(usage={"input_tokens": 7, "output_tokens": 2}, **choose(1))

    m.turns.append(partial(generate, 0))
    for i, backend in enumerate(spares, 1):
        backend.generate = partial(generate, i)
    monkeypatch.setattr(OwnedFinalization, "read", prepare)
    monkeypatch.setattr(invocations, "dispatch", queued)
    try:
        trace = await a.receive(event(a))
        await a.drain()
        assert calls == ([0, 2] if mode == "skip" else list(range(count)))
        assert queue == ["model:2", "model:3"][: count - 1]
        assert preparation == [trace] * count
        assert a.ledger.get("record", trace)["model_calls"] == 2
        assert len(a.ledger.rows("invocation")) == 1
        audit = a.ledger.rows("audit")
        assert not any(e["kind"] in ("model.retry", "model.late_result") for e in audit)
        usage = [e for e in audit if e["kind"] == "model.usage"]
        if mode == "both":
            assert len(usage) == 1 and not photos(c)
            return
        assert len(usage) == 2 and len(photos(c)) == 1
        row = usage[-1]
        assert (row["plugin"], row["backend"]) == (f"picture-model-{count - 1}", f"model:{count}")
        assert (row["input_tokens"], row["output_tokens"], row["timing"]) == (7, 2, "on_time")
        assert [entry["backend"] for entry in row["fallback_from"]] == ["model", "model:2"][
            : count - 1
        ]
        assert row["duration_ms"] == {"chain": 4000, "skip": 3250}.get(mode, 3750)
    finally:
        await finish(a)
