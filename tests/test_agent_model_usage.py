"""agent-spec §11.1: usage is per returned turn, never inferred billing."""

import asyncio
import json
from dataclasses import replace

import pytest

from clytie.agent.late_result import ReplyCall
from clytie.agent.video import WATCH
from clytie.config import thaw
from clytie.kernel.delivery import OwnedFinalization
from clytie.kernel.projection import redact
from clytie.memory.scheduler import RecollectionModel
from clytie.sdk import CancelToken
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import ModelTurn, ToolSpec

from .host_helpers import enable
from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO


def usages(agent):
    return [r for r in agent.ledger.rows("audit") if r["kind"] == "model.usage"]


@pytest.mark.parametrize("ending", ["stop", "error"])
async def test_usage_single_result_and_safe_fields(tmp_path, ending):
    async def response(req, cancel):
        return ModelTurn(
            text="fictional_reply_marker",
            finish=ending,
            usage={"input_tokens": 12, "output_tokens": 7},
        )

    agent, _, _ = await make_agent(tmp_path, response)
    try:
        trace = await agent.receive(event(agent, "fictional_credential_marker"))
        await agent.drain()
        rows = usages(agent)
        assert len(rows) == 1
        row = rows[0]
        assert (
            row.items()
            >= dict(
                trace_id=trace,
                purpose="reply",
                plugin="fake-model",
                input_tokens=12,
                output_tokens=7,
                duration_ms=0,
                prepared=False,
                cached_input_tokens=None,
                cache_write_input_tokens=None,
                image_count=0,
                image_bytes=0,
                finish=ending,
                timing="on_time",
            ).items()
        )
        assert set(row) == {
            "backend",
            "fallback_from",
            "kind",
            "at",
            "trace_id",
            "purpose",
            "plugin",
            "input_tokens",
            "output_tokens",
            "image_count",
            "image_bytes",
            "duration_ms",
            "prepared",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "finish",
            "timing",
        }
        assert "fictional_credential_marker" not in json.dumps(rows)
        assert "fictional_reply_marker" not in json.dumps(rows)
    finally:
        await finish(agent)


async def test_usage_tool_rounds_unknown_and_recollection_not_duplicated(tmp_path):
    agent, _, _ = await make_agent(tmp_path, ECHO, {"finish": "stop", "text": "done"})
    try:
        await agent.receive(event(agent))
        await agent.drain()
        assert len(usages(agent)) == 2
        assert all(r["input_tokens"] is None and r["output_tokens"] is None for r in usages(agent))
        await RecollectionModel(agent).generate(
            sample_request(agent.clock), CancelToken(), purpose="memory.recollect"
        )
        assert len(usages(agent)) == 2
        assert (
            len([r for r in agent.ledger.rows("audit") if r["kind"] == "memory.recollect_model"])
            == 1
        )
    finally:
        await finish(agent)


async def direct(agent, token, *, rewrite=False):
    trace = "a" * 32
    with agent.ledger.transaction():
        agent.ledger.put("record", trace, {"deadline": None})
    finalization = OwnedFinalization(agent.kernel.delivery)
    try:
        return await agent._generate(
            trace, [], [], event(agent).conversation, token, finalization, rewrite=rewrite
        )
    finally:
        finalization.release()


async def test_usage_rewrite(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    try:
        await direct(agent, CancelToken(), rewrite=True)
        assert [r["purpose"] for r in usages(agent)] == ["rewrite"]
    finally:
        await finish(agent)


async def test_usage_exception_has_no_invented_result(tmp_path):
    async def response(req, cancel):
        raise ValueError("fictional_failure")

    agent, _, _ = await make_agent(tmp_path, response)
    try:
        with pytest.raises(ValueError):
            await direct(agent, CancelToken())
        await agent.drain()
        assert usages(agent) == []
        assert agent.ledger.get("record", "a" * 32)["model_calls"] == 1
    finally:
        await finish(agent)


async def test_usage_cancel_after_observation_stays_on_time_once(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    token = CancelToken()
    audit = agent.ledger.audit

    def cancel_during_audit(kind, **data):
        audit(kind, **data)
        if kind == "model.usage":
            token.cancel("test")

    agent.ledger.audit = cancel_during_audit
    try:
        with pytest.raises(asyncio.CancelledError):
            await direct(agent, token)
        await agent.drain()
        assert [r["timing"] for r in usages(agent)] == ["on_time"]
    finally:
        await finish(agent)


async def test_usage_cancel_late_once(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    async def response(req, cancel):
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        return ModelTurn(text="fictional_late", finish="stop", usage={"input_tokens": 9})

    agent, _, _ = await make_agent(tmp_path, response)
    token = CancelToken()
    call = asyncio.create_task(direct(agent, token))
    try:
        await started.wait()
        token.cancel("test")
        await agent.clock.advance_and_drain(agent.kernel.grace)
        with pytest.raises(asyncio.CancelledError):
            await call
        assert usages(agent) == []
        release.set()
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        assert [r["timing"] for r in usages(agent)] == ["late"]
        assert len([r for r in agent.ledger.rows("audit") if r["kind"] == "model.late_result"]) == 1
    finally:
        release.set()
        await finish(agent)


async def test_usage_cancel_already_received_before_result_is_late(tmp_path):
    token = CancelToken()

    async def response(req, cancel):
        token.cancel("test")
        return ModelTurn(finish="stop", usage={"output_tokens": 3})

    agent, _, _ = await make_agent(tmp_path, response)
    try:
        with pytest.raises(asyncio.CancelledError):
            await direct(agent, token)
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        assert [r["timing"] for r in usages(agent)] == ["late"]
    finally:
        await finish(agent)


async def test_late_tool_arguments_follow_request_and_expire_at_audit_time(tmp_path, caplog):
    marker = "fictional-private-note"
    arguments = {"text": "keep this", "note": marker}
    call = {"call_id": "first", "tool": "echo", "arguments": arguments}
    other = {"call_id": "other", "tool": "other_echo", "arguments": arguments}
    late = ModelTurn(
        finish="tool_calls",
        tool_calls=[{**call, "call_id": "late"}, other],
        usage={"output_tokens": 7},
    )

    async def respond(req, cancel):
        # The declaration changes after dispatch. Only the request still has the marker.
        agent.declarations = original
        runtime.registrations = registrations
        agent.clock.advance(1)
        agent.kernel.tokens[req.trace_id].cancel("test")
        return late

    agent, _, model = await make_agent(
        tmp_path, {"finish": "tool_calls", "tool_calls": [call]}, respond
    )
    try:
        original = agent.declarations
        runtime = agent.host.runtimes[agent.cid, "echo-tool"]
        registrations = runtime.registrations
        (registration,) = agent.host.registrations(agent.cid, "tool")
        declaration = thaw(registration.declaration)
        declaration["parameters"]["properties"]["note"] = {
            "type": "string",
            "x-clytie-sensitive": True,
        }
        # A malformed property map in the unused alternative must not lose the whole turn.
        malformed = {
            "oneOf": [declaration["parameters"], {"type": "array", "allOf": [{"properties": []}]}]
        }
        extra = dict(declaration, name="other_echo", parameters=malformed)
        runtime.registrations = tuple(
            replace(r, declaration=declaration) if r is registration else r for r in registrations
        ) + (replace(registration, key="other_echo", declaration=extra),)
        agent.declarations = lambda: {
            **original(),
            "echo": ("echo-tool", declaration),
            "other_echo": ("echo-tool", extra),
        }
        trace = await agent.receive(event(agent))
        await agent.drain()
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        (invocation,) = agent.ledger.rows("invocation")
        expected = {"text": "keep this", "note": "[redacted]"}
        assert invocation["args"] == expected and invocation["status"] == "ok"
        first, second = model.requests
        for request in (first, second):
            echo = next(spec for spec in request.tools if spec.name == "echo")
            assert echo.parameters["properties"]["note"]["x-clytie-sensitive"] is True
            sent = next(s for s in request.tools if s.name == "other_echo")
            assert thaw(sent.parameters) == malformed
        assert late.tool_calls[0].arguments == arguments
        assert late.tool_calls[1].arguments == arguments
        usage = usages(agent)
        assert [row["timing"] for row in usage] == ["on_time", "late"]
        assert usage[-1]["output_tokens"] == 7
        assert marker not in str((usage, agent.log.entries, caplog.text))
        assert "keep this" not in str((usage, agent.log.entries, caplog.text))

        def audit():
            (row,) = [r for r in agent.ledger.rows("audit") if r["kind"] == "model.late_result"]
            return row

        row = audit()
        assert row["trace_id"] == trace
        assert row["content"]["tool_calls"] == [
            {**call, "call_id": "late", "arguments": expected},
            {**other, "arguments": {}},
        ]
        assert marker not in str(agent.ledger.rows("audit"))
        assert marker not in str(
            agent.ledger.project(scene="owner_private", conversation_id="owner")
        )
        agent.clock.advance(24 * 60 * 60 - 1)
        agent.ledger.expire_content(1)
        assert audit() == row
        agent.clock.advance(1)
        agent.ledger.expire_content(1)
        assert audit() == {**row, "content": None}
        assert usages(agent) == usage
    finally:
        await finish(agent)


async def test_late_fallback_uses_filtered_stable_tools(tmp_path, monkeypatch):
    from .test_model_routing import manifest

    manifest(tmp_path)
    token = CancelToken()

    async def primary(req, cancel):
        assert "echo" in {s.name for s in req.tools}
        # The offline worker exits before fallback. The next backend loses echo.
        agent.host.runtimes[agent.cid, "echo-tool"].registrations = ()
        return ModelTurn(finish="error", error={"code": "unavailable", "message": ""}, usage={})

    async def fallback(req, cancel):
        assert "echo" not in {s.name for s in req.tools}
        assert WATCH in req.tools and WATCH.name not in req.callable_tools
        token.cancel("test")
        return ModelTurn(
            finish="tool_calls",
            tool_calls=[
                dict(call_id="gone", tool="echo", arguments={"text": "fictional-offline"}),
                dict(
                    call_id="watch",
                    tool=WATCH.name,
                    arguments={"url": "https://fiction.test/v", "question": "keep"},
                ),
            ],
            usage={"input_tokens": 4},
        )

    agent, _, model = await make_agent(tmp_path, primary)
    try:
        monkeypatch.setattr(agent.host, "_offline_tools", {"echo-tool"})
        monkeypatch.setattr(agent.video, "enabled", lambda: True)
        config = {"variant": "spare", "shared": "test"}
        agent.config["model"]["fallbacks"] = [{"plugin": "route-test", "config": config}]
        agent.host.unit_configs[agent.cid, "route-test"] = [
            {"role": "model", "account": "model:2", "config": config}
        ]
        await enable(agent.host, "route-test")
        (reg,) = agent.host.registrations(agent.cid, "model")
        reg.implementation.features = model.features
        reg.implementation.generate = fallback
        agent.routing.configure()
        with pytest.raises(asyncio.CancelledError):
            await direct(agent, token)
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        (usage,) = usages(agent)
        assert usage["plugin"] == "route-test"
        assert (usage["backend"], usage["timing"], usage["input_tokens"]) == ("model:2", "late", 4)
        (row,) = [r for r in agent.ledger.rows("audit") if r["kind"] == "model.late_result"]
        gone, watch = row["content"]["tool_calls"]
        assert gone == {"call_id": "gone", "tool": "echo", "arguments": {}}
        assert watch["arguments"] == {"url": "[redacted]", "question": "keep"}
        assert "x-clytie-sensitive" not in WATCH.parameters["properties"]["url"]
    finally:
        await finish(agent)


def spec(name, parameters):
    return ToolSpec(name=name, description="test", when_not_to_use="test", parameters=parameters)


def test_late_redaction_keeps_sibling_fields_and_other_tools():
    marked = {"x-clytie-sensitive": True}
    nested = {"oneOf": [{}, {"properties": {"note": marked}}]}
    schema = {"allOf": [{"properties": {"rows": {"items": {"anyOf": [nested, {}]}}}}]}
    picture = spec("picture", schema)
    route = ReplyCall(
        sent_tools=(picture, spec("public", {})),
        image_schemas={"picture": {"properties": {"caption": marked}}},
    )
    result = ModelTurn(
        finish="tool_calls",
        usage={},
        tool_calls=[
            dict(
                call_id="a",
                tool="picture",
                arguments={
                    "rows": [{"note": "fictional-nested", "count": 2}],
                    "caption": "fictional-caption",
                    "images": [1],
                },
            ),
            dict(call_id="b", tool="public", arguments={"note": "visible"}),
        ],
    )
    before = result.model_dump(mode="json")
    content = route.late_content([], result)
    first, second = content["tool_calls"]
    assert first["arguments"] == {
        "rows": [{"note": "[redacted]", "count": 2}],
        "caption": "[redacted]",
        "images": [1],
    }
    assert second == before["tool_calls"][1]
    assert result.model_dump(mode="json") == before


@pytest.mark.parametrize("keyword", ["oneOf", "anyOf"])
@pytest.mark.parametrize("array", [False, True], ids=["object", "array"])
def test_late_union_keeps_the_normal_projection(keyword, array):
    marked = {"x-clytie-sensitive": True}
    obj = {"type": "object", "properties": {"note": marked}}
    detail = {keyword: [obj, {"type": "array", "items": obj}]}
    schema = {"properties": {"detail": detail}}
    row = {"note": "fictional-private", "count": 3}
    args = {"detail": [row] if array else row, "text": "keep", "images": [1]}
    route = ReplyCall(sent_tools=(spec("picture", schema), spec("public", {})))
    result = ModelTurn(
        finish="tool_calls",
        usage={"output_tokens": 3},
        tool_calls=[
            dict(call_id="a", tool="picture", arguments=args),
            dict(call_id="b", tool="public", arguments={"note": "visible"}),
        ],
    )
    before = result.model_dump(mode="json")
    content = route.late_content([], result)
    saved = content["tool_calls"][0]["arguments"]
    assert saved == redact(args, schema)
    clean = {"note": "[redacted]", "count": 3}
    assert saved == {**args, "detail": [clean] if array else clean}
    assert "fictional-private" not in json.dumps(content)
    assert content["tool_calls"][1] == before["tool_calls"][1]
    assert content["usage"] == before["usage"]
    assert result.model_dump(mode="json") == before


def test_late_union_checks_all_sensitive_paths():
    marked = {"x-clytie-sensitive": True}
    left = {"type": "object", "properties": {"left": marked}}
    right = {"type": "object", "properties": {"right": marked}}
    array = {"type": "array", "items": left}
    args = {"left": "fictional-left", "right": "fictional-right", "count": 2}
    result = ModelTurn(
        finish="tool_calls",
        usage={},
        tool_calls=[dict(call_id="a", tool="echo", arguments=args)],
    )

    def project(schema):
        route = ReplyCall(sent_tools=(spec("echo", schema),))
        return route.late_content([], result)["tool_calls"][0]["arguments"]

    assert project({"anyOf": [left, array, right]}) == {
        "left": "[redacted]",
        "right": "[redacted]",
        "count": 2,
    }
    assert project({"allOf": [left, array]}) == {}
    assert project({"oneOf": [array]}) == {}
    wrong = {"type": "object", "properties": {"left": array}}
    assert project({"anyOf": [wrong, array]}) == {}
    assert project({"anyOf": [left, {"type": "array", "items": {"$ref": "#/$defs/x"}}]}) == {}
    opaque = {"patternProperties": {"^note": marked}}
    assert project({"oneOf": [left, {"type": "array", "items": opaque}]}) == {}

    items_first = {"type": "array", "items": {"allOf": [left]}}
    combination_first = {"type": "array", "allOf": [{"items": left}]}
    expected = {**args, "left": "[redacted]"}
    assert project({"oneOf": [left, items_first]}) == expected
    assert project({"oneOf": [left, combination_first]}) == expected
    invalid = {"x-clytie-sensitive": "true"}
    for item in (opaque, invalid, {"$ref": "#/$defs/x"}):
        nested = {"type": "array", "allOf": [{"items": item}]}
        assert project({"anyOf": [left, nested]}) == {}

    for malformed in ([], None, False, 1, "invalid"):
        bad = {"properties": malformed}
        assert project(bad) == {}
        assert project({"anyOf": [{"type": "array", "oneOf": [bad]}, left]}) == {}
    for valid in ({}, {"properties": {}}, {"properties": {"properties": True}}):
        assert project({"oneOf": [left, {"type": "array", "allOf": [valid]}]}) == expected


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#/$defs/missing"},
        {"properties": {"note": {"x-clytie-sensitive": "true"}}},
        {"patternProperties": {"^note": {"x-clytie-sensitive": True}}},
        {"properties": {"note": {"items": {"x-clytie-sensitive": True}}}},
        {"x-clytie-sensitive": True},
    ],
    ids=["reference", "invalid-marker", "unsupported-path", "wrong-shape", "whole-object"],
)
def test_late_opaque_arguments_keep_the_call_only(schema):
    route = ReplyCall(sent_tools=(spec("opaque", schema),))
    result = ModelTurn(
        finish="tool_calls",
        usage={},
        tool_calls=[dict(tool="opaque", call_id="a", arguments={"note": "fictional", "count": 2})],
    )
    content = route.late_content([], result)
    assert content["tool_calls"] == [dict(tool="opaque", call_id="a", arguments={})]


def test_late_conflicting_declarations_do_not_pick_a_winner():
    plain = spec("echo", {})
    marked = spec("echo", {"properties": {"text": {"x-clytie-sensitive": True}}})
    result = ModelTurn(usage={}, **ECHO)
    route = ReplyCall(sent_tools=(plain,), execution_tools=(marked,))
    assert route.late_content([], result)["tool_calls"][0]["arguments"] == {}
