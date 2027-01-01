"""Offline B23b model, routing, selection, activation and limits."""

import asyncio
import importlib.util
import json
import sys

import pytest

from clytie.config import load_home
from clytie.sdk import CancelToken, PluginUnavailable
from clytie.sdk.testing import FakeContext
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import ChatMessage, ImagePart, ProcessResult, TextPart, ToolCall, ToolSpec

from .test_model_routing import (
    ScriptModel,
    audits,
    call,
    failure,
    install,
    reply,
    settings,
    write_yaml,
)
from .test_model_routing import runtime as runtime
from .test_supervisor_smoke import ROOT

root = ROOT / "plugins/cli-model"
spec = importlib.util.spec_from_file_location(
    "offline_model", root / "plugin.py", submodule_search_locations=[str(root)]
)
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)
protocol = sys.modules["offline_model.protocol"]
checks = sys.modules["offline_model.checks"]
codex = checks.codex
runner = sys.modules["offline_model.runner"]
quota = sys.modules["offline_model.quota"]


def profile(**changes):
    return plugin.profiles(
        {
            "profiles": {
                "test": {
                    "preset": "codex",
                    "runner": {"kind": "docker", "image": "fixture"},
                    **changes,
                }
            }
        }
    )["test"]


def ctx_for(root, clock=None, **changes):
    return FakeContext(
        root=root, clock=clock, permissions=["subprocess", "assets.write"], config=changes
    )


def response(text, code=0, stderr=b""):
    return ProcessResult(returncode=code, stdout=text.encode(), stderr=stderr, truncated=False)


def result(*events):
    return response("\n".join(json.dumps(x) for x in events))


def turn(text):
    return dict(type="item.completed", item=dict(type="agent_message", text=text))


def test_selectors():
    custom = dict(type="finished", path="response.value")
    p = profile(
        selectors=dict(
            final=custom,
            usage=dict(
                type="spent",
                path="tokens",
                fields=dict(
                    input_tokens="n.total",
                    output_tokens="out",
                    cached_input_tokens="hit",
                    cache_write_input_tokens="write",
                ),
            ),
        )
    )
    assert (
        p["selectors"]["final"] == custom
        and p["selectors"]["error"]
        and p["selectors"]["ignore_errors"]
    )
    assert profile()["selectors"]["final"]["item_type"] == "agent_message"
    output = protocol.decode(
        result(
            dict(type="finished", response=dict(value="a")),
            dict(type="spent", tokens=dict(n=dict(total=7), out=-1, hit=True)),
            dict(type="finished", response=dict(value="b")),
        ),
        p,
    )
    assert output.text == "b" and output.usage.input_tokens == 7
    assert (
        output.usage.output_tokens
        is output.usage.cached_input_tokens
        is output.usage.cache_write_input_tokens
        is None
    )
    with pytest.raises(runner.CheckFailed, match="invalid_response"):
        protocol.decode(result(dict(type="finished", response=dict(value=0))), p)
    assert protocol.decode(result(turn("a"), turn("b")), profile()).text == "b"
    assert protocol.decode(response("hello"), profile(output="text")).text == "hello"


@pytest.mark.parametrize(
    "changes,path",
    [
        (dict(output="text", selectors={}), "selectors"),
        (dict(selectors=dict(final=dict(type="event"))), "final.path"),
        (dict(selectors=dict(final=dict(type="event", path=".bad"))), "final.path"),
        (
            dict(selectors=dict(usage=dict(type="u", path="n", fields=dict(extra="u")))),
            "fields.extra",
        ),
        (dict(selectors=dict(error=[dict(path="message")])), "error[0].type"),
        (dict(selectors=dict(error=[dict(type="e", path="v", item_type=2)])), "item_type"),
        (dict(selectors=dict(ignore_errors=["["])), "ignore_errors[0]"),
        (dict(quota=dict(source="fake")), "quota.source"),
        *[
            (
                dict(quota=dict(source="codex_rate_limits", min_remaining_ratio=v)),
                "min_remaining_ratio",
            )
            for v in [0, 1, False]
        ],
    ],
)
def test_validation(changes, path):
    with pytest.raises(ValueError) as error:
        profile(**changes)
    assert str(error.value).startswith("profiles.test.") and path in str(error.value)


@pytest.mark.parametrize(
    "message,expected",
    [
        (
            "The 'example' model is not supported when using Codex with a ChatGPT account.",
            "invalid_request",
        ),
        (
            "Invalid schema for response_format 'codex_output_schema': invalid schema keyword.",
            "invalid_request",
        ),
        (
            "Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again.",
            "auth_invalid",
        ),
        ("You’ve hit your usage limit.", "quota_exhausted"),
        ("You've hit your usage limit.", "cli_failed"),
        (
            "Your access token could not be refreshed automatically. Please log out and sign in again.",
            "cli_failed",
        ),
        (
            "Your access token could not be refreshed. Please log out and sign in again.",
            "auth_invalid",
        ),
        (
            "Your access token could not be refreshed because your refresh token was already used. Please log out and sign in again.",
            "auth_invalid",
        ),
        ("stream disconnected before completion: example", "transient"),
        ("auth limit", "cli_failed"),
    ],
)
def test_evidence_errors(message, expected):
    for output in [
        response("", 1, message.encode()),
        result(dict(type="turn.failed", error=dict(message=message))),
    ]:
        with pytest.raises(runner.CheckFailed) as exc:
            protocol.decode(output, profile())
        assert str(exc.value) == expected


@pytest.mark.parametrize(
    "data",
    [
        "",
        "not JSON",
        '{"result":{"type":"reply","text":""}}',
        *[
            json.dumps({"result": {"type": "tool_calls", "calls": calls}})
            for calls in [
                [dict(name="other", arguments="{}")],
                [dict(name="echo", arguments="[]")],
                [dict(name="echo", arguments="42")],
                [],
                [dict(name="echo", arguments="{}")] * 5,
            ]
        ],
    ],
)
def test_invalid_response(data):
    with pytest.raises(runner.CheckFailed, match="invalid_response"):
        protocol.decode(response(data), profile(output="text"), ["echo"])


async def test_stable_input_images_and_history(tmp_path):
    ctx = ctx_for(tmp_path)
    refs = [await ctx.asset_writer.put(bytes([n]), "image/png", "fixture") for n in range(3)]

    def msg(role, text):
        return ChatMessage(role=role, parts=[TextPart(text=text)])

    req = sample_request(ctx.clock).model_copy(
        update=dict(
            messages=[
                msg("system", "first"),
                msg("system", "second"),
                ChatMessage(role="user", parts=[ImagePart(asset=r) for r in refs]),
                msg("system", "added"),
                ChatMessage(
                    role="assistant",
                    tool_calls=[ToolCall(tool="echo", call_id="c1", arguments={"text": "example"})],
                ),
                ChatMessage(role="tool", tool_call_id="c1", parts=[TextPart(text="returned")]),
            ],
            tools=[
                ToolSpec(
                    name="echo", description="echo tool", when_not_to_use="none", parameters={}
                )
            ],
        )
    )
    p = profile(max_images=2)

    async def prepare():
        with runner.exchange(ctx) as folder:
            data, images, names = await protocol.prepare(
                req, folder, p, ctx.assets, CancelToken(), ctx.log
            )
            assert names == ["echo"] and [(folder / x).read_bytes() for x in images] == [
                b"\1",
                b"\2",
            ]
            assert (folder / "instructions.md").read_bytes() == b"first\nsecond"
            text = data.decode()
            assert "[图片没有附上][图片 1][图片 2]" in text
            assert (
                text.index("echo tool")
                < text.index("[user]")
                < text.index("[system] added")
                < text.index('"call_id":"c1"')
                < text.index("[tool c1] returned")
            )
            return data

    assert await prepare() == await prepare()


def active(ctx, p):
    backend = plugin.Model(ctx, p, "test", "fixture", "low", asyncio.Semaphore(1))
    backend.blocked = None
    return backend


def stage_cases():
    # Equal-size responses with indistinguishable legacy call fields.
    def calls(*args, name="marker_tool"):
        items = [dict(name=name, arguments=a) for a in args]
        return json.dumps(dict(result=dict(type="tool_calls", calls=items)))

    def answer(text):
        return json.dumps(dict(result=dict(type="reply", text=text)))

    for stage, text in [
        ("blank_final", ""),
        ("outer_json", "marker_output"),
        ("schema", calls(1)),
        ("tool_arguments", calls("marker_argument")),
        ("tool_arguments", calls("[]")),
        ("empty_reply", answer(" ")),
        ("outer_json", "NaN"),
        ("schema", calls()),
        ("schema", calls(*(["{}"] * 5))),
        ("schema", calls("{}", name="unknown")),
        ("schema", answer(None)),
        ("schema", '{"result":{"type":"reply"}}'),
        ("schema", '{"result":{"type":"reply","text":"ok","extra":0}}'),
        ("tool_arguments", calls("{}", "NaN", "bad")),
        ("stop", answer("ok")),
        ("tool_calls", calls("{}")),
        ("tool_calls", calls(*(["{}"] * 4))),
    ]:
        # Pad after JSON encoding so escapes do not change the logged byte count.
        yield stage, response(json.dumps(turn(text)).ljust(512)), "tools"
    yield "schema", result(turn(calls("{}"))), "none_allowed"
    yield "stop", result(turn(answer("ok"))), "none_allowed"
    yield "stop", result(turn("marker_output")), "plain"


@pytest.mark.parametrize("expected,proc,mode", list(stage_cases()))
async def test_structured_stage(tmp_path, expected, proc, mode):
    await check_call(tmp_path, proc, expected, mode=mode)


@pytest.mark.parametrize(
    "expected,proc,options",
    [
        ("invalid_event", response("{"), {}),
        ("invalid_event", response("[]", 1, b"marker_rule"), {}),
        ("invalid_event", result(dict(type="item.started", item={})), {}),
        ("invalid_event", response("{"), dict(cut=True)),
        (
            "invalid_event",
            response("[" * 5000, stderr=b"marker_rule"),
            dict(cut=True, rule="invalid_request"),
        ),
        ("cli_failed", response("{", 1), {}),
        ("matched_rule", response("{", 1, b"marker_rule marker_stderr"), {}),
        ("matched_rule", response("{", stderr=b"marker_rule"), dict(rule="invalid_event")),
        ("matched_rule", response("{", stderr=b"marker_rule"), dict(rule="unexpected_event")),
        ("matched_rule", response("x", stderr=b"marker_rule"), dict(rule="missing_final")),
        ("matched_rule", response('{"type":"error","message":"marker_rule"}\n{'), {}),
        ("invalid_request", response("{", stderr=b"marker_rule"), dict(rule="invalid_request")),
        ("truncated", result(turn("ok")), dict(cut=True)),
        ("missing_final", response(""), {}),
        ("missing_final", result(dict(type="item.updated", item=turn("x")["item"])), {}),
        ("missing_final", result(turn("ok"), turn(None)), {}),
        ("missing_final", result(turn(1)), {}),
        ("blank_final", result(turn("ok"), turn(" \t")), {}),
        ("stop", result(turn(""), turn("ok")), {}),
        (
            "stop",
            result(dict(type="error", message=next(iter(codex.STARTUP_WARNINGS))), turn("ok")),
            {},
        ),
        ("unexpected_error_item", result(dict(type="item.completed", item=dict(type="error"))), {}),
        (
            "tool_activity",
            result(dict(type="item.started", item=dict(type="command_execution"))),
            {},
        ),
        ("empty_output", response(""), dict(output="text")),
        ("empty_output", response(" "), dict(output="text")),
        ("truncated", response(" "), dict(output="text", cut=True)),
        (
            "text_decode",
            response("").model_copy(update=dict(stdout=b"\xff")),
            dict(output="text", cut=True),
        ),
        (
            "matched_rule",
            response("", stderr=b"marker_rule").model_copy(update=dict(stdout=b"\xff")),
            dict(output="text"),
        ),
        ("stop", response("marker_output"), dict(output="text")),
        ("invalid_response", response(""), dict(custom=True)),
    ],
)
async def test_event_stage(tmp_path, expected, proc, options):
    await check_call(tmp_path, proc, expected, **options)


async def check_call(
    tmp_path,
    proc,
    expected,
    *,
    mode="plain",
    cut=False,
    custom=False,
    output="jsonl",
    rule="invalid_response",
):
    ctx = ctx_for(tmp_path)
    p = profile(
        runner=dict(kind="direct"),
        output=output,
        errors=[
            dict(pattern="marker_rule", code=rule),
            dict(pattern="marker_rule", code="invalid_request"),
        ],
    )
    backend = active(ctx, p)
    if custom:
        p.pop("preset")
        backend.name = "codex"
    req = sample_request(ctx.clock)
    ref = await ctx.asset_writer.put(b"marker_image", "image/png", "fixture")
    req = req.model_copy(
        update=dict(
            messages=[
                ChatMessage(
                    role="user", parts=[TextPart(text="marker_input"), ImagePart(asset=ref)]
                )
            ]
        )
    )
    if mode != "plain":
        spec = ToolSpec(
            name="marker_tool", description="fixture", when_not_to_use="none", parameters={}
        )
        req = req.model_copy(
            update=dict(tools=[spec], callable_tools=[] if mode == "none_allowed" else None)
        )

    async def run(args, *, input, **opts):
        assert ("--output-schema" in args) == (mode != "plain")
        assert b"marker_input" in input and ("marker_tool" in input.decode()) == (mode != "plain")
        return proc.model_copy(update=dict(truncated=cut))

    ctx.subprocess.run = run
    answer = await backend.generate(req, CancelToken())
    (entry,) = ctx.log.entries
    level, event, fields = entry
    assert (level, event) == ("info", "cli_model.call")
    assert fields["output_bytes"] == len(proc.stdout) and fields["images"] == 1
    stage = None
    if expected in ("stop", "tool_calls"):
        assert answer.finish == expected and fields["code"] is None
        if expected == "tool_calls":
            assert len(answer.tool_calls) == len(
                json.loads(json.loads(proc.stdout)["item"]["text"])["result"]["calls"]
            )
    else:
        code = expected
        if expected not in (
            "invalid_request",
            "cli_failed",
            "tool_activity",
            "unexpected_error_item",
            "invalid_response",
        ):
            code, stage = "invalid_response", expected
        assert answer.error.code == fields["code"] == code and answer.error.message == ""
        assert await ctx.storage.get("last_error:" + backend.name) == code
    assert "marker_" not in str(entry) + str(ctx.storage._values) + str(answer.error)
    assert "response_stage" not in str(ctx.storage._values) + str(answer)
    assert fields.get("response_stage") == stage and ("response_stage" in fields) == bool(stage)


async def test_result_stage(tmp_path, monkeypatch):
    def fail(**kwargs):
        raise ValueError("marker_exception")

    monkeypatch.setattr(protocol, "ModelTurn", fail)
    await check_call(tmp_path, result(turn("ok")), "other")

    def propagate(**kwargs):
        raise RuntimeError("marker_exception")

    monkeypatch.setattr(protocol, "ModelTurn", propagate)
    with pytest.raises(RuntimeError, match="marker_exception"):
        await check_call(tmp_path, result(turn("ok")), "stop")


def plain(**extra):
    return dict(
        runner=dict(kind="direct"),
        command=["fake", "{model}", "{instructions}", "{schema}"],
        schema_flag="--schema",
        context_chars=60_000,
        **extra,
    )


@pytest.mark.parametrize("count", [1, 2])
async def test_real_loop_cli_fallback(runtime, tmp_path, count):
    agent, channel, primary = runtime
    primary.turns.extend(
        [
            dict(
                finish="tool_calls",
                tool_calls=[dict(tool="echo", call_id="first", arguments=dict(text="prior"))],
            ),
            failure("invalid_response"),
        ]
    )
    ctx = ctx_for(tmp_path, agent.clock)
    p = plugin.profiles(dict(profiles=dict(test=plain())))["test"]
    backend = active(ctx, p)
    inputs = []

    async def run(args, *, input, **options):
        inputs.append(input.decode())
        assert "--schema" in args
        assert options["inherit_env"] is False
        data = dict(type="reply", text="done")
        if len(inputs) == 1:
            data = dict(
                type="tool_calls",
                calls=[
                    dict(name="echo", arguments=json.dumps({"text": f"next{i}"}))
                    for i in range(count)
                ],
            )
        return response(json.dumps(dict(result=data)))

    ctx.subprocess.run = run
    install(agent, backend)
    assert (await reply(agent))["exec_status"] == "ok"
    assert len(inputs) == 2 and len(channel.sent) == 1
    assert "prior" in inputs[0] and "[tool first]" in inputs[0]
    assert inputs[1].count("[tool cli_") == count
    assert len(agent.ledger.rows("invocation")) == 1 + count
    assert [r["backend"] for r in audits(agent, "model.usage")] == ["model", "model:2", "model:2"]


@pytest.mark.parametrize("case", ["cancel", "timeout"])
async def test_busy_cancel_deadline_cleanup(tmp_path, case):
    ctx = ctx_for(tmp_path)
    p = plugin.profiles(dict(profiles=dict(test=plain(wait_seconds=2))))["test"]
    backend = active(ctx, p)
    started = asyncio.Event()

    async def wait(*args, **opts):
        started.set()
        await asyncio.Event().wait()

    ctx.subprocess.run = wait
    request = sample_request(ctx.clock)
    token = CancelToken()
    running = asyncio.create_task(backend.generate(request, token))
    await started.wait()
    second = asyncio.create_task(backend.generate(request, CancelToken()))
    for _ in range(6):
        await ctx.clock.sleep(0)
    ctx.clock.advance(3)
    assert (await second).error.code == "busy"
    if case == "cancel":
        token.cancel()
    else:
        ctx.clock.advance(60)
    assert (await running).finish == ("cancelled" if case == "cancel" else "deadline")
    assert not backend.gate.locked() and not list((ctx.storage.path / "exchange").iterdir())
    calls = [f for _, tag, f in ctx.log.entries if tag == "cli_model.call"]
    assert len(calls) == 1 and "response_stage" not in calls[0]


@pytest.mark.parametrize(
    "key,value", [("backend", "model:3"), ("scenes", ["bad"]), ("conversations", ["bad"])]
)
def test_prefer_validation(tmp_path, key, value):
    home, config, path = settings(tmp_path)
    config["model_routing"] = {
        "prefer": [{"backend": "model:2", "scenes": ["owner_private"], key: value}]
    }
    write_yaml(path, config)
    report = load_home(home)
    assert not report.valid and "prefer" in str(report.errors)


async def test_stage_stays_on_failed_backend(runtime, tmp_path):
    agent, _, primary = runtime
    ctx = ctx_for(tmp_path, agent.clock)
    backend = active(ctx, profile(runner=dict(kind="direct")))

    async def malformed(*args, **kwargs):
        return result(turn("marker_output"))

    ctx.subprocess.run = malformed
    primary.turns.extend(
        [backend.generate, backend.generate, dict(finish="stop", text="ok"), backend.generate]
    )
    spare = ScriptModel(
        dict(
            finish="tool_calls",
            tool_calls=[dict(tool="echo", call_id="first", arguments=dict(text="sample"))],
        ),
        dict(finish="stop", text="done"),
        dict(finish="stop", text="done"),
        failure("invalid_request"),
    )
    install(agent, spare)
    notices = []
    agent.forward_model_route = notices.append
    for i in range(3):
        assert (await reply(agent, text=f"fixture {i}"))["exec_status"] == "ok"
    await reply(agent, text="fixture last")
    usage = audits(agent, "model.usage")
    assert [x["backend"] for x in usage] == ["model:2", "model:2", "model:2", "model", "model:2"]
    assert [x["finish"] for x in usage] == ["tool_calls", "stop", "stop", "stop", "error"]
    assert [x["fallback_from"] for x in usage] == [
        [dict(backend="model", code="invalid_response")] if i in (0, 2, 4) else [] for i in range(5)
    ]
    assert len(primary.requests) == len(spare.requests) == 4 and not agent.routing.cooling
    changes = audits(agent, "model.route_changed")
    assert [x["code"] for x in changes] == ["invalid_response", "recovered"]
    assert [n["direction"] for n in notices] == ["away", "back"]
    assert len(agent.ledger.rows("invocation")) == 1
    assert "marker_" not in str([usage, changes, notices, ctx.log.entries])
    assert "response_stage" not in str([usage, changes, notices])
    calls = [f for _, tag, f in ctx.log.entries if tag == "cli_model.call"]
    assert len(calls) == 3
    stage = "outer_json"
    for fields in calls:
        assert fields.get("response_stage") == stage and ("response_stage" in fields) == bool(stage)


async def test_prefer_order_cursor_and_exclusions(runtime):
    agent, _, primary = runtime
    preferred = ScriptModel(
        dict(
            finish="tool_calls",
            tool_calls=[dict(tool="echo", call_id="fictional", arguments={"text": "test"})],
        ),
        failure("busy"),
    )
    other = ScriptModel()
    install(agent, preferred, other)
    agent.config["model_routing"] = dict(
        prefer=[
            dict(backend="model:2", scenes=["owner_private"], conversations=["test_group"]),
            dict(backend="model:3", scenes=["owner_private"]),
        ]
    )
    assert (await reply(agent))["exec_status"] == "ok"
    rows = audits(agent, "model.usage")
    assert [r["backend"] for r in rows] == ["model:2", "model"]
    assert rows[-1]["fallback_from"] == [dict(backend="model:2", code="busy")]
    assert not agent.routing.cooling and not agent.routing.last
    assert not audits(agent, "model.route_changed")
    await call(agent, conversation_id="test_group")
    assert len(preferred.requests) == 3
    for opts in [
        {},
        {"purpose": "attention", "conversation_id": "test_group"},
        {"purpose": "recollect", "conversation_id": "test_group"},
        {"conversation_id": "other"},
    ]:
        await call(agent, **opts)
    assert len(preferred.requests) == 3 and len(primary.requests) == 5 and not other.requests
    assert agent.routing.status()["chat"]["prefer"] == agent.config["model_routing"]["prefer"]


async def test_unavailable_and_warnings(runtime):
    agent, _, _ = runtime
    unavailable = ScriptModel()

    def broken():
        raise PluginUnavailable("check_required")

    unavailable.features = broken
    good = ScriptModel()
    features = good.features().model_copy(update={"warnings": ["unisolated_agent"]})
    good.features = lambda: features
    install(agent, unavailable, good)
    _, off, on = agent.routing.status()["chat"]["backends"]
    assert off["reason"] == "model.fallbacks[0]: check_required"
    assert on["warnings"] == ["unisolated_agent"]
    with pytest.raises(PluginUnavailable) as exc:
        install(agent, attention=unavailable)
    assert exc.value.code == "check_required"


class QuotaHandle:
    def __init__(self, ctx):
        self.messages = []
        self.stopped = False
        self.ctx = ctx

    async def write(self, data):
        self.messages.append(json.loads(data)["method"])

    async def read_line(self, cancel):
        if len(self.messages) == 1:
            return b'{"id":1,"result":{}}\n'
        assert self.messages == ["initialize", "initialized", "account/rateLimits/read"]
        return json.dumps(
            dict(
                id=2,
                result=dict(
                    rateLimits=dict(
                        primary=dict(
                            usedPercent=98, resetsAt=int(self.ctx.clock.now().timestamp()) + 7200
                        )
                    )
                ),
            )
        ).encode()

    async def stop(self):
        self.stopped = True


async def test_quota_gates_share_and_retention(tmp_path):
    raw = plain(quota=dict(source="codex_rate_limits", min_remaining_ratio=0.1))
    ctx = ctx_for(tmp_path, profiles={"test": raw}, profile="test", model="sample")
    handles = []
    available = asyncio.Event()

    async def start(args):
        assert "app-server" in args and "--stdio" in args
        handles.append(QuotaHandle(ctx))
        await available.wait()
        if len(handles) > 1:
            raise OSError("fictional secret")
        return handles[-1]

    ctx.subprocess.start = start
    one, two, off = plugin.Plugin(), plugin.Plugin(), plugin.Plugin()
    await off.start(ctx)
    assert off.backend.blocked == "check_required"
    assert not handles
    await off.stop()
    resolved = plugin.profiles({"profiles": {"test": raw}})["test"]
    fingerprint = checks.fingerprint(resolved, "sample", "fictional", None)
    await ctx.storage.set(
        checks.key("test", "sample"), dict(scope="full", passed=True, fingerprint=fingerprint)
    )
    await one.start(ctx)
    await two.start(ctx)
    model = one.create_model()
    assert model.reader is two.backend.reader and model.gate is two.backend.gate
    assert (await model.generate(sample_request(ctx.clock), CancelToken())).finish == "stop"
    assert len(handles) == 1 and not handles[0].stopped
    available.set()
    await model.reader.task
    assert handles[0].stopped
    count = len(ctx.subprocess.calls)
    turn = await model.generate(sample_request(ctx.clock), CancelToken())
    assert turn.error.code == "quota_exhausted" and len(ctx.subprocess.calls) == count
    assert (turn.quota.windows[0].resets_at - ctx.clock.now()).total_seconds() == 7200
    ctx.clock.advance(599)
    await two.backend.generate(sample_request(ctx.clock), CancelToken())
    assert len(handles) == 1
    ctx.clock.advance(1)
    status = await one.status({})
    assert status["json"]["profiles"]["test"]["quota"]["windows"][0]["remaining_ratio"] == 0.02
    assert len(handles) == 1
    await two.backend.generate(sample_request(ctx.clock), CancelToken())
    await model.reader.task
    assert len(handles) == 2 and "fictional secret" not in str(ctx.log.entries)
    assert any(key == "cli_model.quota_failed" for _, key, _ in ctx.log.entries)
    ctx.clock.advance(3001)
    assert (await model.generate(sample_request(ctx.clock), CancelToken())).finish == "stop"
    await model.reader.task
    ctx.clock.advance(15 * 24 * 3600)
    assert (await one.status({}))["json"]["profiles"]["test"]["quota"] == "无"
    await one.stop()
    await two.stop()
    assert not list((ctx.storage.path / "exchange").iterdir())


async def test_binding_requires_pass_and_restart(tmp_path):
    raw = plain(agent=True, allow_unisolated_agent=True, output="jsonl")
    ctx = ctx_for(tmp_path, profiles={"test": raw}, profile="test", model="sample")
    resolved = plugin.profiles({"profiles": {"test": raw}})["test"]
    unit = plugin.Plugin()
    await unit.start(ctx)
    assert await unit.backend.quota() == "unknown"
    await ctx.storage.set(
        checks.key("test", "sample"),
        dict(
            scope="full",
            passed=True,
            fingerprint=checks.fingerprint(resolved, "sample", "fictional", None),
        ),
    )
    with pytest.raises(PluginUnavailable) as e:
        unit.create_model().features()
    assert e.value.code == "check_required"
    await unit.stop()
    await unit.start(ctx)
    assert list(unit.create_model().features().warnings) == ["unisolated_agent"]
    await unit.stop()
    ctx.subprocess.result = response("changed")
    await unit.start(ctx)
    assert unit.backend.blocked == "check_required"
    await unit.stop()
    raw["allow_unisolated_agent"] = False
    ctx = ctx_for(tmp_path, profiles={"test": raw}, profile="test", model="sample")
    await unit.start(ctx)
    assert unit.backend.blocked == "unisolated_agent" and not ctx.subprocess.calls
    await unit.stop()


async def test_backend_unavailable_and_content_free(tmp_path):
    ctx = ctx_for(tmp_path)
    backend = active(ctx, plugin.profiles(dict(profiles=dict(test=plain())))["test"])

    async def fail(*args, **kwargs):
        raise FileNotFoundError("fictional private")

    ctx.subprocess.run = fail
    assert (
        await backend.generate(sample_request(ctx.clock), CancelToken())
    ).error.code == "unavailable"

    async def rejected(*args, **kwargs):
        return response("fictional private", 1, b"fictional private")

    ctx.subprocess.run = rejected
    bad = await backend.generate(sample_request(ctx.clock), CancelToken())
    assert bad.error.code == "cli_failed" and not bad.error.message
    assert "fictional" not in str(ctx.log.entries).lower()
    assert not list((ctx.storage.path / "exchange").iterdir())


async def test_prefer_does_not_touch_protection(runtime):
    from .test_model_routing import quota as snapshot

    agent, _, primary = runtime
    spare = ScriptModel(dict(finish="stop", text="ok", quota=snapshot(agent, 0)))
    install(agent, spare)
    agent.config["model_routing"] = dict(
        prefer=[dict(backend="model:2", conversations=["test_group"])]
    )
    before = vars(agent.protection).copy()
    await call(agent, conversation_id="test_group")
    assert before == vars(agent.protection) and not primary.requests


async def test_fake_docker_runs_fake_cli(tmp_path):
    """Exercise the two command boundaries, with no installed CLI or Docker."""
    ctx = ctx_for(tmp_path)
    docker = tmp_path / "docker.py"
    cli = tmp_path / "worker.py"
    docker.write_text(
        """import json,pathlib,sys,subprocess
args=sys.argv[1:]
pathlib.Path("args.json").write_text(json.dumps(args))
cmd=args[args.index("fake-image")+1:]
assert cmd[0]=="codex"
sys.exit(subprocess.call([sys.executable,"worker.py",*cmd[1:]]))
""",
        encoding="utf8",
    )
    cli.write_text(
        """import json,sys
assert sys.stdin.buffer.read()
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"ok"}}))
print(json.dumps({"type":"turn.completed"}))
""",
        encoding="utf8",
    )

    async def run(args, *, input, inherit_env, timeout_s):
        assert args[0] == "docker" and not inherit_env
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(docker),
            *args[1:],
            cwd=tmp_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate(input)
        return ProcessResult(
            returncode=process.returncode, stdout=stdout, stderr=stderr, truncated=False
        )

    ctx.subprocess.run = run
    model = active(ctx, profile())
    model.image = "fake-image"
    assert (await model.generate(sample_request(ctx.clock), CancelToken())).text == "ok"
    args = json.loads((tmp_path / "args.json").read_text())
    assert args[0] == "run" and args[args.index("-C") + 1] == "/work"
    assert "--env" not in args and "--read-only" in args
    assert not list((ctx.storage.path / "exchange").iterdir())


async def test_sdk_unchecked_model_registration_and_first_backend(tmp_path):
    from .host_helpers import enable, host

    home, config, path = settings(tmp_path)
    config["plugins"]["cli-model"] = {
        "enabled": True,
        "config": {"profiles": {"test": plain(agent=True)}},
    }
    config["model"]["fallbacks"] = [
        {"plugin": "cli-model", "config": {"profile": "test", "model": "fictional"}}
    ]
    write_yaml(path, config)
    report = load_home(home)
    assert report.valid, report.errors
    fake = ctx_for(tmp_path).subprocess
    h = host(home, backends=lambda cid, pid: {"subprocess": fake})
    h.configure_report(report)
    try:
        await enable(h, "cli-model")
        reg = next(r for r in h.registrations("companion_a", "model") if r.plugin_id == "cli-model")
        assert reg.key == "model:2"
        with pytest.raises(PluginUnavailable) as caught:
            reg.implementation.features()
        assert caught.value.code == "unisolated_agent"
    finally:
        await h.close()


async def test_sdk_model_contract(tmp_path):
    from clytie.sdk.testing.contracts import assert_model_contract

    ctx = ctx_for(tmp_path)
    backend = active(ctx, plugin.profiles(dict(profiles=dict(test=plain())))["test"])
    await assert_model_contract(backend, sample_request(ctx.clock))


async def test_primary_cli_requires_check_before_start(tmp_path):
    import shutil

    import yaml

    from clytie.sdk.testing import MockClock
    from clytie.supervisor.companion import Companion, StartupBlocked

    home = tmp_path / "home"
    shutil.copytree(ROOT / "examples/home", home)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_bytes())
    config["plugins"]["cli-model"] = dict(
        enabled=True,
        config=dict(
            profiles=dict(
                test=dict(
                    command=[sys.executable, "{model}"],
                    context_chars=5000,
                    runner=dict(kind="direct"),
                )
            )
        ),
    )
    config["model"] = dict(plugin="cli-model", config=dict(profile="test", model="sample"))
    write_yaml(path, config)
    assert load_home(home).valid
    companion = Companion(home, "companion_a", MockClock(), repo_root=ROOT)
    with pytest.raises(StartupBlocked) as e:
        await companion.start()
    assert e.value.reason == "check_required"


async def test_threshold_cooldown_matches_reset(runtime, tmp_path):
    from datetime import timedelta

    from clytie.sdk.types import QuotaSnapshot

    from .test_model_routing import quota as make_quota

    agent, _, primary = runtime
    ctx = ctx_for(tmp_path, agent.clock)
    p = profile(quota=dict(source="codex_rate_limits", min_remaining_ratio=0.1))
    backend = active(ctx, p)
    backend.reader = quota.Reader(ctx, "test", p, "fake")
    backend.reader.at = ctx.clock.monotonic()
    backend.reader.latest = QuotaSnapshot.model_validate(make_quota(agent, 0.03))
    primary.turns.append(failure("busy"))
    install(agent, backend, ScriptModel())
    assert (await call(agent)).finish == "stop"
    assert agent.routing.cooldown("model:2") == (
        agent.clock.now() + timedelta(seconds=7),
        "quota_exhausted",
    )
    assert not ctx.subprocess.calls and not agent.routing.cooldown("model")


async def test_unbound_status_does_not_launch(tmp_path):
    ctx = ctx_for(
        tmp_path,
        profiles={"test": {"preset": "codex", "runner": dict(kind="docker", image="dummy")}},
    )
    unit = plugin.Plugin()
    await unit.start(ctx)
    try:
        assert (await unit.status({}))["json"]["profiles"]["test"]["quota"] == "无"
        assert not ctx.subprocess.calls and not ctx.subprocess.handles
    finally:
        await unit.stop()


class OfflineDocker:
    image = "sha256:" + "a" * 64

    def __init__(self):
        self.ready = False
        self.probes = self.versions = self.calls = 0

    async def run(self, args, **kwargs):
        assert args[0] == "docker" and not kwargs["inherit_env"]
        if args[1] == "image":
            self.probes += 1
            if not self.ready:
                return response("", 1)
            return response(self.image)
        assert args[1] == "run" and self.image in args
        if "--version" in args:
            self.versions += 1
            return response("fixture version")
        self.calls += 1
        return response("fictional answer")


def docker_profile():
    return {**plain(), "runner": dict(kind="docker", image="fixture")}


async def approve(
    storage, raw, model="sample", version="fixture version", image=OfflineDocker.image
):
    resolved = plugin.profiles(dict(profiles=dict(test=raw)))["test"]
    await storage.set(
        checks.key("test", model),
        dict(
            scope="full",
            passed=True,
            fingerprint=checks.fingerprint(resolved, model, version, image),
        ),
    )


async def environment_status(unit):
    return (await unit.status({}))["json"]["profiles"]["test"]["environment"]


async def test_pending_docker_recollect_falls_back_and_recovers(tmp_path):
    import shutil

    import yaml

    from clytie.backup.coordination import run_sync
    from clytie.memory.scheduler import RecollectionModel
    from clytie.plugin_host.support import FileStorage
    from clytie.sdk.testing import MockClock
    from clytie.supervisor.companion import Companion

    home = tmp_path / "home"
    shutil.copytree(ROOT / "examples/home", home)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_bytes())
    # Both fake recollection backends are text-only.
    raw = dict(
        command=["fake", "{model}"], runner=dict(kind="docker", image="fixture"), context_chars=4096
    )
    config["plugins"]["cli-model"] = dict(enabled=True, config=dict(profiles=dict(test=raw)))
    config.setdefault("memory", {})["recollect"] = dict(
        enabled=False,
        model=dict(
            plugin="cli-model",
            config=dict(profile="test", model="sample"),
            fallbacks=[dict(plugin="fake-model", config={})],
        ),
    )
    write_yaml(path, config)
    report = load_home(home)
    assert report.valid, report.errors
    clock = MockClock()
    companion = Companion(home, "companion_a", clock, repo_root=ROOT)
    docker = OfflineDocker()
    companion.host.backends = lambda *args: {"subprocess": docker}
    storage = FileStorage(companion.host.snapshots.state_path("companion_a", "cli-model"), clock)
    await approve(storage, raw)
    try:
        assert await companion.start()
        agent = companion.agent
        unit = companion.host.runtimes["companion_a", "cli-model"].plugin
        assert await environment_status(unit) == "environment_pending"
        model = RecollectionModel(agent)

        async def request():
            return await model.generate(sample_request(clock), CancelToken(), purpose="recollect")

        assert (await request()).finish == "stop"
        usage = (await run_sync(agent.ledger, lambda: audits(agent, "memory.recollect_model")))[-1]
        assert usage["backend"] == "recollect_model:2"
        assert usage["fallback_from"] == [dict(backend="recollect_model", code="unavailable")]
        assert docker.probes == 1 and docker.calls == 0
        docker.ready = True
        clock.advance(299)
        assert (await request()).finish == "stop"
        assert docker.probes == 1 and docker.calls == 0
        clock.advance(1)
        assert (await request()).text == "fictional answer"
        assert (await run_sync(agent.ledger, lambda: audits(agent, "memory.recollect_model")))[-1][
            "backend"
        ] == "recollect_model"
        assert await environment_status(unit) == "verified"
        assert (docker.probes, docker.versions, docker.calls) == (2, 1, 1)
    finally:
        await companion.stop()


@pytest.mark.parametrize("changed", [False, True])
async def test_pending_recheck_single_flight_and_mismatch(tmp_path, changed):
    raw = docker_profile()
    ctx = ctx_for(tmp_path, profiles={"test": raw}, profile="test", model="sample")
    docker = ctx.subprocess = OfflineDocker()
    await approve(ctx.storage, raw)
    one, two = plugin.Plugin(), plugin.Plugin()
    await one.start(ctx)
    await two.start(ctx)

    async def pair():
        return await asyncio.gather(
            *(
                unit.create_model().generate(sample_request(ctx.clock), CancelToken())
                for unit in (one, two)
            )
        )

    try:
        assert one.backend.features().context_chars == 60_000
        assert await environment_status(one) == "environment_pending"
        ctx.clock.advance(300)
        assert all(t.error.code == "unavailable" for t in await pair())
        assert docker.probes == 2
        docker.ready = True
        if changed:
            docker.image = "sha256:" + "b" * 64
        ctx.clock.advance(299)
        assert all(t.error.code == "unavailable" for t in await pair())
        assert docker.probes == 2 and docker.calls == 0
        ctx.clock.advance(1)
        first = await one.create_model().generate(sample_request(ctx.clock), CancelToken())
        assert await environment_status(two) == ("check_required" if changed else "verified")
        second = await two.create_model().generate(sample_request(ctx.clock), CancelToken())
        turns = (first, second)
        if changed:
            assert all(t.error.code == "check_required" for t in turns)
            assert await environment_status(one) == "check_required"
            ctx.clock.advance(300)
            assert all(t.error.code == "check_required" for t in await pair())
            assert not docker.calls
        else:
            assert all(t.finish == "stop" for t in turns)
            assert await environment_status(one) == "verified"
            assert docker.calls == 2
        assert docker.probes == 3 and docker.versions == 1
    finally:
        await one.stop()
        await two.stop()


@pytest.mark.parametrize(
    "prior",
    [None, dict(scope="full", passed=False), dict(scope="environment_and_bait", passed=True)],
)
async def test_offline_without_complete_pass_stays_disabled(tmp_path, prior):
    ctx = ctx_for(tmp_path, profiles={"test": docker_profile()}, profile="test", model="sample")
    ctx.subprocess = OfflineDocker()
    if prior:
        await ctx.storage.set(checks.key("test", "sample"), dict(prior, fingerprint="fictional"))
    unit = plugin.Plugin()
    await unit.start(ctx)
    try:
        with pytest.raises(PluginUnavailable) as error:
            unit.create_model().features()
        assert error.value.code == "check_required"
        assert await environment_status(unit) == "check_required"
        assert ctx.subprocess.calls == 0
    finally:
        await unit.stop()


async def test_startup_version_timeout_defers_reader(tmp_path):
    raw = {**docker_profile(), "quota": {"source": "codex_rate_limits"}}
    ctx = ctx_for(tmp_path, profiles={"test": raw}, profile="test", model="sample")
    await approve(ctx.storage, raw)
    entered = asyncio.Event()

    async def stalled(args, **kwargs):
        if args[1] == "image":
            return response(OfflineDocker.image)
        if "--version" in args:
            entered.set()
            await asyncio.Event().wait()
        assert args[1] == "kill"
        return response("")

    ctx.subprocess.run = stalled
    unit = plugin.Plugin()
    start = asyncio.create_task(unit.start(ctx))
    await entered.wait()
    ctx.clock.advance(7)
    await start
    try:
        assert unit.backend.features().supports_tools
        assert await environment_status(unit) == "environment_pending"
        assert not ctx.subprocess.handles and await unit.backend.quota() == "unknown"
        assert not list((ctx.storage.path / "exchange").iterdir())
    finally:
        await unit.stop()


async def test_unisolated_agent_warning_once_per_start(tmp_path):
    raw = plain(agent=True, allow_unisolated_agent=True, output="jsonl")
    ctx = ctx_for(tmp_path, profiles={"test": raw}, profile="test", model="sample")
    await approve(ctx.storage, raw, version="fictional", image=None)
    for n in (1, 2):
        first, other = plugin.Plugin(), plugin.Plugin()
        await first.start(ctx)
        await other.start(ctx)
        try:
            assert list(first.backend.features().warnings) == ["unisolated_agent"]
            assert ctx.log.entries.count(("warning", "unisolated_agent", {"profile": "test"})) == n
        finally:
            await other.stop()
            await first.stop()


@pytest.mark.parametrize(
    "field,value,stable",
    [
        ("max_concurrent", 3, True),
        ("wait_seconds", 5, True),
        ("quota", {"source": "codex_rate_limits", "min_remaining_ratio": 0.2}, True),
        ("command", ["changed"], False),
        ("errors", [], False),
        ("runner", {"kind": "docker", "image": "replacement"}, False),
    ],
)
def test_fingerprint_runtime_only_fields(field, value, stable):
    p = profile()

    def digest(settings):
        return checks.fingerprint(settings, "sample", "version", "image")

    assert (digest(p) == digest({**p, field: value})) is stable
