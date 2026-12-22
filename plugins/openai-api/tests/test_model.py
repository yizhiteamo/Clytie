"""Fake HTTP only; no account or online API access."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from clytie.sdk import CancelToken
from clytie.sdk.testing import FakeLog, MockClock, assert_model_contract
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import HttpResponse

MARKER = "fictional-model-credential"


def response(*, status=200, data=None):
    return HttpResponse(
        status=status,
        headers={},
        body=json.dumps(
            data
            or {
                "choices": [{"message": {"content": "fictional reply"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 5,
                    "prompt_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
                },
            }
        ).encode(),
    )


class Credentials:
    async def read(self, ref):
        assert ref == "model_test"
        return MARKER


class Http:
    def __init__(self, result):
        self.result, self.calls = result, []

    async def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        if callable(self.result):
            return await self.result()
        return self.result


@pytest.fixture
def setup():
    spec = importlib.util.spec_from_file_location(
        "openai_api_test", Path(__file__).parents[1] / "model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def create(result=None):
        ctx = SimpleNamespace(
            clock=MockClock(),
            credentials=Credentials(),
            http=Http(result or response()),
            log=FakeLog(),
            config={
                "base_url": "https://example.invalid/v1",
                "model": "fictional-model",
                "api_key_ref": "model_test",
                "context_chars": 20_000,
            },
        )
        return ctx, module.OpenAIModel(ctx)

    return create


async def test_contract_usage_quota_and_explicit_model(setup):
    ctx, model = setup()
    request = sample_request(ctx.clock)
    await assert_model_contract(model, request)
    turn = await model.generate(request, CancelToken())
    assert turn.usage.input_tokens == 11 and turn.usage.output_tokens == 5
    assert turn.usage.cached_input_tokens == 3
    assert turn.usage.cache_write_input_tokens == 2
    count = len(ctx.http.calls)
    assert await model.quota() == "unknown" and len(ctx.http.calls) == count
    args, kwargs = ctx.http.calls[0]
    assert args == ("POST", "https://example.invalid/v1/chat/completions")
    assert kwargs["headers"]["Authorization"] == "Bearer " + MARKER
    body = json.loads(kwargs["body"])
    assert body["model"] == "fictional-model" and body["stream"] is False
    assert "max_tokens" not in body and "max_completion_tokens" not in body
    assert model.features().supports_tools and model.features().supports_images
    assert not model.features().agent_type


@pytest.mark.parametrize(
    "status,identifier,expected",
    [
        (401, "invalid_api_key", "auth_invalid"),
        (403, "forbidden", "auth_invalid"),
        (429, "insufficient_quota", "quota_exhausted"),
        (429, "rate_limit_exceeded", "rate_limited"),
        (503, "server_error", "transient"),
        (400, "bad_request", "invalid_request"),
    ],
)
async def test_safe_errors_no_retry(setup, status, identifier, expected):
    ctx, model = setup(
        response(status=status, data={"error": {"code": identifier, "message": MARKER}})
    )
    turn = await model.generate(sample_request(ctx.clock), CancelToken())
    assert turn.finish == "error" and turn.error.code == expected
    assert len(ctx.http.calls) == 1
    assert MARKER not in turn.model_dump_json() + repr(ctx.log.entries)


@pytest.mark.parametrize("error", [TimeoutError(MARKER), OSError(MARKER)])
async def test_transport_errors_are_safe(setup, error):
    ctx, model = setup(error)
    turn = await model.generate(sample_request(ctx.clock), CancelToken())
    assert turn.error.code == "transient"
    assert MARKER not in turn.model_dump_json() + repr(ctx.log.entries)


@pytest.mark.parametrize("status", [400, 429, 503])
async def test_error_diagnostics_allowlisted_fields(setup, status):
    fields = {
        "code": "invalid_schema",
        "type": "invalid_request_error",
        "param": "tools[0].function.parameters",
    }
    ctx, model = setup(response(status=status, data={"error": {**fields, "message": MARKER}}))
    turn = await model.generate(sample_request(ctx.clock), CancelToken())
    logged = ctx.log.entries[-1][2]
    assert {k: logged["openai_error_" + k] for k in fields} == fields
    assert logged["http_status"] == status
    assert MARKER not in repr(ctx.log.entries) + turn.model_dump_json()
    assert len(ctx.http.calls) == 1


@pytest.mark.parametrize(
    "value",
    [
        None,
        1,
        True,
        {},
        [],
        "",
        "a" * 65,
        "a\nb",
        "a\n",
        "a b",
        "a/b",
        "é",
        "Ａ",
        "value:" + MARKER,
    ],
)
@pytest.mark.parametrize("field", ["code", "type", "param"])
async def test_error_diagnostics_reject_invalid_values(setup, value, field):
    ctx, model = setup(response(status=400, data={"error": {field: value, "message": MARKER}}))
    turn = await model.generate(sample_request(ctx.clock), CancelToken())
    assert "openai_error_" + field not in ctx.log.entries[-1][2]
    assert turn.error.code == "invalid_request"
    assert MARKER not in repr(ctx.log.entries) + turn.model_dump_json()


async def test_error_diagnostics_length_boundary_and_success_ignored(setup):
    fields = {"code": "A" * 64, "type": "a-z_09.[]", "param": "messages[0].content"}
    ctx, model = setup(response(status=400, data={"error": fields}))
    await model.generate(sample_request(ctx.clock), CancelToken())
    assert all(ctx.log.entries[-1][2]["openai_error_" + k] == v for k, v in fields.items())
    ctx, model = setup(
        response(
            data={
                "error": fields,
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            }
        )
    )
    assert (await model.generate(sample_request(ctx.clock), CancelToken())).finish == "stop"
    assert not ctx.log.entries


async def test_cancel_and_deadline_release_http(setup):
    for reason in ("cancelled", "deadline"):
        started, closed = asyncio.Event(), asyncio.Event()

        async def pending():
            started.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()

        ctx, model = setup(pending)
        request, token = sample_request(ctx.clock), CancelToken()
        task = asyncio.create_task(model.generate(request, token))
        await started.wait()
        if reason == "cancelled":
            token.cancel("test")
        else:
            await ctx.clock.advance_and_drain(
                (request.budget.deadline - ctx.clock.now()).total_seconds()
            )
        if reason == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).finish == reason
        assert closed.is_set()


async def test_tool_call_roundtrip_and_unknown_usage(setup):
    data = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "echo", "arguments": '{"text":"fictional"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    ctx, model = setup(response(data=data))
    req = sample_request(ctx.clock)
    result = await model.generate(req, CancelToken())
    assert result.finish == "tool_calls" and result.tool_calls[0].arguments == {"text": "fictional"}
    assert result.usage.input_tokens is None and result.usage.output_tokens is None
    assert result.usage.cached_input_tokens is None
    assert result.usage.cache_write_input_tokens is None
    from clytie.sdk.types import ChatMessage, TextPart

    req = req.model_copy(
        update={
            "messages": [
                *req.messages,
                ChatMessage(role="assistant", tool_calls=result.tool_calls),
                ChatMessage(
                    role="tool", tool_call_id="call_a", parts=[TextPart(text="fictional output")]
                ),
            ]
        }
    )
    await model.generate(req, CancelToken())
    messages = json.loads(ctx.http.calls[-1][1]["body"])["messages"]
    assert messages[-2]["tool_calls"][0]["function"]["arguments"] == '{"text": "fictional"}'
    assert messages[-1] == {"role": "tool", "tool_call_id": "call_a", "content": "fictional output"}


async def test_image_reads_authorized_asset_and_never_fetches_raw_ref(setup):
    import base64

    from clytie.sdk.types import AssetRef, ChatMessage, ImagePart

    ctx, model = setup()
    data = b"fictional image"
    asset = AssetRef(asset_id="a" * 64, media_type="image/png", size=len(data), origin="test")
    reads = []

    class Assets:
        async def info(self, asset_id):
            reads.append(("info", asset_id))
            return asset

        async def read(self, asset_id):
            reads.append(("read", asset_id))
            return data

    ctx.assets = Assets()
    req = sample_request(ctx.clock).model_copy(
        update={"messages": [ChatMessage(role="user", parts=[ImagePart(asset=asset)])]}
    )
    assert (await model.generate(req, CancelToken())).finish == "stop"
    body = json.loads(ctx.http.calls[0][1]["body"])
    assert (
        body["messages"][0]["content"][0]["image_url"]["url"]
        == "data:image/png;base64," + base64.b64encode(data).decode()
    )
    assert reads == [("info", asset.asset_id), ("read", asset.asset_id)]
    assert body["messages"][0]["content"][0]["image_url"]["detail"] == "high"
    req = req.model_copy(
        update={
            "messages": [
                ChatMessage(
                    role="user", parts=[ImagePart(raw_ref="https://example.invalid/private")]
                )
            ]
        }
    )
    assert (await model.generate(req, CancelToken())).error.code == "invalid_request"
    assert len(ctx.http.calls) == 1


@pytest.mark.parametrize(
    "data",
    [
        {"choices": []},
        {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]},
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "id": "x",
                                "type": "function",
                                "function": {"name": "echo", "arguments": "not json"},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ],
)
async def test_malformed_or_incomplete_result_is_not_success(setup, data):
    ctx, model = setup(response(data=data))
    result = await model.generate(sample_request(ctx.clock), CancelToken())
    assert result.finish == "error" and not result.tool_calls


async def test_unavailable_credential_does_not_send(setup):
    from clytie.sdk import CredentialUnavailable

    ctx, model = setup()

    async def missing(ref):
        raise CredentialUnavailable("unknown_ref")

    ctx.credentials.read = missing
    result = await model.generate(sample_request(ctx.clock), CancelToken())
    assert result.error.code == "auth_invalid" and not ctx.http.calls


@pytest.mark.parametrize("mode", ["chat", "responses"])
@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "mixed",
        "empty",
        "unknown",
        "duplicate",
        "conflict",
        "refused",
        "blocked",
        "safety_violation",
        "content_policy_violation",
        "moderation_blocked",
        "caption",
        "boolean",
        "path",
        "multiple",
    ],
)
async def test_final_image_reply_protocol(setup, mode, case, tmp_path):
    from io import BytesIO

    from PIL import Image

    from clytie.sdk.testing import FakeContext
    from clytie.sdk.types import ChatMessage, ImagePart

    ctx, model = setup()
    model.api = mode
    model.prompt_cache = True
    files = FakeContext(root=tmp_path, permissions=["assets.write"])
    out = BytesIO()
    Image.new("RGB", (5, 5)).save(out, "PNG")
    ref = await files.asset_writer.put(out.getvalue(), "image/png", "fixture")
    ctx.assets = files.assets
    msg = ChatMessage(role="user", parts=[ImagePart(asset=ref)])
    req = sample_request(ctx.clock).model_copy(
        update=dict(
            messages=[msg],
            tools=[],
            callable_tools=[],
            reply_image_candidates=[dict(number=8, image_index=1)],
        )
    )
    images = {
        "empty": [],
        "unknown": [8, 9],
        "duplicate": [8, 8],
        "boolean": [True],
        "path": ["file"],
    }.get(case, [8])
    args = json.dumps({"text": "\ud800" if case == "caption" else "", "images": images})
    calls = [("core_final_image_reply", args)]
    if case == "multiple":
        calls *= 2
    if case == "mixed":
        calls.append(("fixture", "{}"))
    text = "conflict" if case == "conflict" else ""
    if mode == "responses":
        output = [
            dict(type="function_call", call_id=str(i), name=name, arguments=params)
            for i, (name, params) in enumerate(calls)
        ]
        if case == "refused":
            output.append(dict(type="refusal"))
        if text:
            output.append(dict(type="message", content=[dict(type="output_text", text=text)]))
        data = dict(status="completed", output=output)
    else:
        message = dict(
            content=text,
            refusal="refusal" if case == "refused" else None,
            tool_calls=[
                dict(type="function", id=str(i), function=dict(name=name, arguments=params))
                for i, (name, params) in enumerate(calls)
            ],
        )
        data = dict(choices=[dict(message=message, finish_reason="tool_calls")])
    ctx.http.result = (
        response(
            status=400,
            data={"error": {"code": "content_policy_violation" if case == "blocked" else case}},
        )
        if case in ("blocked", "safety_violation", "content_policy_violation", "moderation_blocked")
        else response(data=data)
    )
    turn = await model.generate(req, CancelToken())
    assert len(ctx.http.calls) == 1
    body = json.loads(ctx.http.calls[0][1]["body"])
    assert "core_final_image_reply" in str(body["tool_choice"])
    field = "input" if mode == "responses" else "messages"
    assert "网页图号" in str(body[field][-1])
    assert body[field][-1]["role"] == ("developer" if mode == "responses" else "system")
    plain = await model._body(req.model_copy(update={"reply_image_candidates": []}), CancelToken())
    assert json.loads(plain)[field] == body[field][:-1]
    if case in ("blocked", "safety_violation", "content_policy_violation", "moderation_blocked"):
        assert turn.error.code == "incomplete_response"
    if case == "ok":
        assert turn.finish == "stop" and list(turn.reply_images) == [8] and not turn.tool_calls
    else:
        assert turn.finish == "error" and not turn.reply_images and not turn.tool_calls


@pytest.mark.parametrize("state", ["completed", None, "failed", "in_progress", "incomplete"])
def test_final_choice_requires_completed_item_without_replay(setup, state):
    _, model = setup()
    model.api = "responses"
    function = dict(
        type="function_call",
        call_id="fixture",
        name="core_final_image_reply",
        arguments=json.dumps(dict(text="fixture", images=[1])),
    )
    if state is not None:
        function["status"] = state
    data = dict(
        status="completed", output=[dict(type="reasoning", id="unit", summary=[]), function]
    )
    decoded = model._decode(response(data=data), trace_id="unit", selecting=True)
    if state in ("completed", None):
        assert decoded.finish == "tool_calls"
    else:
        assert decoded.error.code == "invalid_response"
        assert not decoded.text and not decoded.tool_calls and not decoded.reply_images
    assert not model._reasoning
