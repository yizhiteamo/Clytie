"""Offline B23d acceptance: a scripted Docker process speaks line-delimited v2 RPC."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from clytie.sdk import CancelToken, PluginUnavailable
from clytie.sdk.testing import FakeContext, MockClock
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import ChatMessage, ImagePart, ProcessResult, TextPart, ToolSpec

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "resident_fixture", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)]
)
mod = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = mod
SPEC.loader.exec_module(mod)
checks = sys.modules[SPEC.name + ".checks"]
codex = checks.codex
schema = Draft202012Validator(
    json.loads((ROOT / "plugin.json").read_text(encoding="utf8"))["config"]
)
IMAGE = "sha256:" + "a" * 64
VERSION = "codex-cli " + codex.VERSION
REJECTION = "The 'fictional' model is not supported when using Codex with a ChatGPT account."
ERRORS = {
    "quota_exhausted": "You’ve hit your usage limit.",
    "auth_invalid": "Your access token could not be refreshed. Please log out and sign in again.",
    "transient": "stream disconnected before completion: fixture",
    "cli_failed": "unknown failure",
    "invalid_request": "Invalid schema for response_format 'codex_output_schema': fixture",
}


def raw(**changes):
    return {
        "preset": "codex",
        "runner": {"kind": "docker", "image": "fixture:1", "volumes": {"fake-login": codex.HOME}},
        "resident": True,
        **changes,
    }


def config(**changes):
    return dict(
        profiles={"test": raw(**changes)}, profile="test", model="fictional", reasoning_effort="low"
    )


def resolved(**changes):
    return mod.profiles(config(**changes))["test"]


@pytest.mark.parametrize(
    "bad",
    [
        {"resident_restart_hours": 0},
        {"resident_restart_hours": 73},
        {"resident": False, "resident_restart_hours": 2},
        {"runner": {"kind": "direct"}},
        {"runner": {"kind": "wrapper", "prefix": ["fictional"]}},
        {"preset": "unknown"},
    ],
)
def test_invalid_resident(bad):
    assert not schema.is_valid(config(**bad))
    with pytest.raises(ValueError):
        resolved(**bad)


def test_defaults_and_fingerprint():
    def fp(p):
        return checks.fingerprint(p, "fixture", VERSION, IMAGE)

    assert resolved()["resident_restart_hours"] == 6
    normal = raw()
    normal.pop("resident")
    assert fp(mod.profiles({"profiles": {"test": normal}})["test"]) == fp(resolved(resident=False))
    assert fp(resolved()) != fp(resolved(resident=False))
    for h in [1, 72]:
        assert schema.is_valid(config(resident_restart_hours=h))
        assert fp(resolved(resident_restart_hours=h)) == fp(resolved())
    no_preset = raw()
    del no_preset["preset"]
    assert not schema.is_valid(dict(profiles={"test": no_preset}))


class Server:
    def __init__(self, docker):
        self.docker = docker
        self.out = asyncio.Queue()
        self.methods = []
        self.threads = {}
        self.closed = False
        self.started = asyncio.Event()
        self.interrupted = asyncio.Event()
        self.turns = []
        self.injected = None
        self.counter = 0
        self.returncode = None
        self.mode = "ok"

    def emit(self, **e):
        self.out.put_nowait(json.dumps(e).encode() + b"\n")

    def notify(self, k, m, **params):
        self.emit(method=m, params=dict(threadId=k, **params))

    def complete(self, k, text="fictional", status="completed"):
        if status == "completed":
            self.notify(k, "item/completed", item=dict(type="agentMessage", text=text))
            self.notify(
                k,
                "thread/tokenUsage/updated",
                tokenUsage=dict(
                    last=dict(
                        inputTokens=21, cachedInputTokens=9, cacheWriteInputTokens=5, outputTokens=2
                    )
                ),
            )
        self.notify(k, "turn/completed", turn=dict(id="turn_" + k, status=status))

    async def write(self, line):
        event = json.loads(line)
        m = event["method"]
        self.methods.append(m)
        p = event.get("params", {})
        k = p.get("threadId")

        def reply(**value):
            self.emit(id=event["id"], result=value)

        if m == "initialize":
            reply(userAgent="fixture")
        elif m == "initialized":
            pass
        elif m == "config/read":
            reply(
                config=dict(
                    model_auto_compact_token_limit=1_000_000,
                    sqlite_home="/tmp/db",
                    log_dir="/tmp/log",
                    service_tier=self.docker.tier,
                )
            )
        elif m == "account/rateLimits/read":
            reply(rateLimits=dict(primary=dict(usedPercent=self.docker.used)))
        elif m == "thread/start":
            assert p["ephemeral"] and not p["dynamicTools"] and p["approvalPolicy"] == "never"
            assert p["sandbox"] == "read-only" and "serviceTier" not in p
            self.counter += 1
            k = f"t{self.counter}"
            self.threads[k] = p
            reply(
                thread=dict(id=k, ephemeral=True, path=None),
                sandbox=dict(type="readOnly"),
                model=p["model"],
                approvalPolicy="never",
                serviceTier=None,
            )
        elif m == "thread/unsubscribe":
            del self.threads[k]
            reply(status="unsubscribed")
        elif m == "thread/inject_items":
            self.injected = p["items"][0]["content"][0]["text"]
            reply()
        elif m == "turn/interrupt":
            assert p["turnId"] == "turn_" + k
            self.interrupted.set()
            reply()
            if self.mode != "stuck":
                self.complete(k, status="interrupted")
        elif m == "turn/start":
            t = self.threads[k]
            self.turns.append((k, p, t))
            self.started.set()
            assert p.get("effort") == "low"
            invalid = p["model"].startswith("gpt-invalid-")
            if self.mode in ERRORS:
                self.emit(id=event["id"], error=dict(message=ERRORS[self.mode]))
                return
            if self.mode == "early_tool":
                self.notify(k, "item/started", item=dict(type="commandExecution"))
                return
            if self.mode == "warning":
                self.notify(
                    k,
                    "item/completed",
                    item=dict(type="error", message=next(iter(codex.STARTUP_WARNINGS))),
                )
            if invalid or self.mode == "unknown":
                self.notify(
                    k, "item/completed", item=dict(type="error", message="fixture metadata")
                )
            reply(turn=dict(id="turn_" + k))
            self.notify(k, "turn/started", turn=dict(id="turn_" + k))
            if self.mode == "late_warning":
                self.notify(
                    k,
                    "item/completed",
                    item=dict(type="error", message=next(iter(codex.STARTUP_WARNINGS))),
                )
            if self.mode == "empty":
                self.notify(k, "turn/completed", turn=dict(id="turn_" + k, status="completed"))
                return
            if self.mode == "mismatch":
                self.notify(k, "turn/completed", turn=dict(id="wrong", status="completed"))
                return
            self.notify(k, "item/started", item=dict(type="userMessage"))
            prompt = p["input"][-1]["text"]
            if self.mode in ("hold", "stuck") or "一百种" in prompt:
                return
            if self.mode == "tool":
                self.notify(k, "item/started", item=dict(type="commandExecution", text="private"))
                return
            if self.mode == "bad_json":
                self.out.put_nowait(b"{")
                return
            if self.mode == "exit":
                self.out.put_nowait(None)
                return
            if invalid or self.mode == "rejected":
                self.notify(k, "error", error=dict(message=REJECTION))
                self.complete(k, status="failed")
                return
            if self.mode == "malformed":
                self.complete(k, "{")
                return
            text = "fruit"
            if "outputSchema" in p:
                target = next(
                    (x for x in ("fictional_a", "fictional_b", "echo") if x in prompt), None
                )
                r = dict(type="reply", text="hello")
                if target:
                    r = dict(type="tool_calls", calls=[dict(name=target, arguments='{"value":1}')])
                text = json.dumps(dict(result=r))
            elif len(p["input"]) == 3:
                assert all(x["url"].startswith("data:image/png;base64,") for x in p["input"][:2])
                text = "red AZ blue BY"
            elif self.injected and self.docker.leak:
                text = self.injected
            self.complete(k, text)
        else:
            raise AssertionError(m)

    async def read_line(self, cancel):
        return await self.out.get()

    async def stop(self, timeout_s=5):
        self.closed = True
        self.returncode = 0


class Docker:
    def __init__(self, ctx):
        self.ctx = ctx
        self.servers = []
        self.starts = []
        self.used = 21
        self.offline = False
        self.tier = None
        self.leak = False
        self.failed_cleanup = False
        self.kills = []

    async def start(self, args, **kwargs):
        assert not kwargs.get("env")
        assert args[:3] == ["docker", "run", "--rm"]
        assert args.count("--mount") == 1 and args.count("--tmpfs") == 6
        assert not {"--env", "-e", "--env-file", "--privileged"} & set(args)
        assert "--read-only" in args and args[args.index("--cap-drop") + 1] == "ALL"
        assert "no-new-privileges" in args and "-i" in args and "/exchange" not in str(args)
        assert "type=volume,src=fake-login,dst=" + codex.HOME in args
        assert all(flag in args for flag in codex.DISABLED)
        assert set(codex.OPTIONS) <= set(args)
        assert {
            'sqlite_home="/tmp/db"',
            'log_dir="/tmp/log"',
            f"model_auto_compact_token_limit={1_000_000}",
        } <= set(args)
        assert "app-server" in args and IMAGE in args and "--strict-config" in args
        self.starts.append(args)
        if self.offline:
            raise OSError()
        server = Server(self)
        self.servers.append(server)
        return server

    async def run(self, args, **kwargs):
        assert not kwargs["inherit_env"]

        def resp(s):
            return ProcessResult(returncode=0, stdout=s.encode(), stderr=b"", truncated=False)

        if args[1] == "image":
            return resp(IMAGE)
        if args[1] == "kill":
            self.kills.append(args[-1])
            if self.failed_cleanup:
                raise OSError
            return resp("")
        if args[1] == "container":
            mounts = [dict(Type="volume", Name="fake-login", Destination=codex.HOME)]
            return resp(json.dumps(mounts) + "\n" + self.ctx.clock.now().isoformat())
        assert args[1] == "run" and "/exchange" not in str(args)
        assert not ("exec" in args and "--help" not in args)
        if "--entrypoint" in args:
            await asyncio.Event().wait()
        if "--version" in args:
            return resp(VERSION)
        if "features" in args:
            return resp(
                "\n".join(
                    f"{n} stable {str(n in codex.KNOWN_ENABLED).lower()}" for n in codex.DISABLED
                )
                + "\nskip_host_skill_discovery stable true"
            )
        if "--help" in args:
            return resp(" ".join(codex.COMMAND))
        assert "--print-startup-config" in args
        return resp("{}")


async def context(root, **changes):
    ctx = FakeContext(
        root=root, config=config(**changes), permissions=["subprocess", "assets.write"]
    )
    ctx.subprocess = Docker(ctx)
    p = resolved(**changes)
    await ctx.storage.set(
        checks.key("test", "fictional"),
        dict(
            scope="full",
            passed=True,
            fingerprint=checks.fingerprint(p, "fictional", VERSION, IMAGE),
        ),
    )
    return ctx


async def spin(pred):
    clock = MockClock()
    for _ in range(500):
        if pred():
            return
        await clock.sleep(0)
    assert pred()


async def boot(ctx):
    plugin = mod.Plugin()
    await plugin.start(ctx)
    return plugin


async def generate(p, req=None, cancel=None):
    return await p.backend.generate(req or sample_request(p.ctx.clock), cancel or CancelToken())


async def test_binding_quota_images_status_stop(tmp_path):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    q = await boot(ctx)
    (server,) = ctx.subprocess.servers
    try:
        await spin(lambda: p.backend.reader.latest is not None)
        assert server.methods.count("account/rateLimits/read") == 1
        assert (await p.backend.quota()).windows[0].remaining_ratio == 0.79
        ref = await ctx.asset_writer.put(b"abc", "image/png", "fixture")
        req = sample_request(ctx.clock).model_copy(
            update=dict(
                messages=[
                    ChatMessage(role="system", parts=[TextPart(text="rule")]),
                    ChatMessage(role="user", parts=[ImagePart(asset=ref)]),
                ],
                tools=[
                    ToolSpec(name="echo", description="echo", when_not_to_use="none", parameters={})
                ],
            )
        )
        result = await generate(p, req)
        assert result.finish == "tool_calls" and result.tool_calls[0].arguments == {"value": 1}
        assert result.usage.input_tokens == 21 and result.usage.cached_input_tokens == 9
        assert result.usage.cache_write_input_tokens == 5
        server.mode = "warning"
        assert (await generate(q)).finish == "stop"
        assert ctx.log.entries[-1][-1]["startup_warnings"] == 1
        assert ctx.log.entries[-1][-1]["mode"] == "resident"
        assert "rule" not in str(ctx.log.entries)
        (a, params, t), (b, _, _) = server.turns
        assert a != b and not server.threads and t["baseInstructions"] == "rule"
        assert params["input"][0]["url"] == "data:image/png;base64,YWJj"
        assert "outputSchema" in params and "serviceTier" not in params
        assert not list((ctx.storage.path / "exchange").iterdir())
        await p.stop()
        assert not server.closed
    finally:
        await q.stop()
    assert server.closed and ctx.subprocess.kills


async def profile_status(p):
    return (await p.status({}))["json"]["profiles"]["test"]


@pytest.mark.parametrize("split", [True, False])
async def test_multiple_resident(tmp_path, split):
    ctx = await context(tmp_path)
    if not split:
        ctx = FakeContext(
            root=tmp_path,
            config=dict(profiles=dict(test=raw(), second=raw()), profile="test", model="fictional"),
        )
    p = await boot(ctx)
    if split:
        other = FakeContext(
            root=tmp_path,
            config=dict(profiles=dict(second=raw()), profile="second", model="fictional"),
        )
        q = await boot(other)
        with pytest.raises(PluginUnavailable) as err:
            q.backend.features()
        assert err.value.code == "multiple_resident"
        assert ctx.subprocess.servers[0].closed
        await q.stop()
    with pytest.raises(PluginUnavailable) as err:
        p.backend.features()
    assert err.value.code == "multiple_resident"
    assert (await profile_status(p))["environment"] == "multiple_resident"
    await p.stop()


@pytest.mark.parametrize("case", ["deadline", "cancel", "stuck"])
async def test_interrupt(tmp_path, case):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    try:
        (srv,) = ctx.subprocess.servers
        srv.mode = "stuck" if case == "stuck" else "hold"
        token = CancelToken()
        job = asyncio.create_task(generate(p, cancel=token))
        await spin(srv.started.is_set)
        await ctx.clock.drain()
        if case == "deadline":
            ctx.clock.advance(61)
        else:
            token.cancel()
        await spin(srv.interrupted.is_set)
        if case == "stuck":
            await ctx.clock.advance_and_drain(9)
            assert not srv.closed
            await ctx.clock.advance_and_drain(1)
            await spin(lambda: len(ctx.subprocess.servers) == 2)
            assert srv.closed and p.backend.resident.reason == "interrupt_timeout"
        else:
            assert not srv.closed
        await spin(job.done)
        assert (await job).finish == ("deadline" if case == "deadline" else "cancelled")
        srv.mode = "ok"
        assert (await generate(p)).finish == "stop"
    finally:
        await p.stop()


@pytest.mark.parametrize(
    ("mode", "error", "reason"),
    [
        ("exit", "unavailable", "exit"),
        ("bad_json", "unavailable", "protocol_error"),
        ("tool", "tool_activity", "tool_activity"),
        ("unknown", "unexpected_error_item", "unexpected_error_item"),
        ("rejected", "invalid_request", None),
        ("malformed", "invalid_response", None),
        ("early_tool", "tool_activity", "tool_activity"),
        ("late_warning", "unexpected_error_item", "unexpected_error_item"),
        ("empty", "invalid_response", None),
        ("mismatch", "unavailable", "protocol_error"),
        *((code, code, None) for code in ERRORS),
    ],
)
async def test_faults(tmp_path, mode, error, reason):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    try:
        (server,) = ctx.subprocess.servers
        server.mode = mode
        req = sample_request(ctx.clock)
        if mode == "malformed":
            req = req.model_copy(
                update={
                    "tools": [
                        ToolSpec(
                            name="echo", description="echo", when_not_to_use="none", parameters={}
                        )
                    ]
                }
            )
        turn = await generate(p, req)
        assert turn.error.code == error
        if reason:
            await spin(lambda: len(ctx.subprocess.servers) == 2)
            assert server.closed
            assert (await generate(p)).finish == "stop"
        else:
            assert not server.closed
        assert (await profile_status(p))["resident"]["last_rebuild_reason"] == reason
        assert "private" not in str(ctx.log.entries)
    finally:
        await p.stop()


async def test_rotation_queues_and_busy(tmp_path):
    ctx = await context(tmp_path, resident_restart_hours=1, wait_seconds=2)
    p = await boot(ctx)
    try:
        (server,) = ctx.subprocess.servers
        await ctx.clock.advance_and_drain(3599)
        server.mode = "hold"
        one = asyncio.create_task(generate(p))
        await spin(server.started.is_set)
        await ctx.clock.advance_and_drain(1)
        assert (await profile_status(p))["resident"]["uptime_seconds"] == 3600
        queued = asyncio.create_task(generate(p))
        await ctx.clock.advance_and_drain(2.1)
        assert (await queued).error.code == "busy"
        assert not server.closed and len(server.turns) == 1
        another = asyncio.create_task(generate(p))
        await ctx.clock.drain()
        server.complete(server.turns[0][0])
        await spin(another.done)
        assert (await one).text == "fictional" and (await another).text == "fruit"
        assert server.closed and len(ctx.subprocess.servers) == 2
        assert p.backend.resident.reason == "scheduled"
    finally:
        await p.stop()


@pytest.mark.parametrize("problem", ["offline", "tier"])
async def test_pending(tmp_path, problem):
    ctx = await context(tmp_path)
    ctx.subprocess.offline = problem == "offline"
    ctx.subprocess.tier = "fast" if problem == "tier" else None
    p = await boot(ctx)
    try:
        assert p.backend.features().supports_tools
        assert (await profile_status(p))["environment"] == "environment_pending"
        assert (await generate(p)).error.code == "unavailable"
        ctx.subprocess.offline = False
        ctx.subprocess.tier = None
        await ctx.clock.advance_and_drain(299)
        assert (await generate(p)).error.code == "unavailable"
        assert len(ctx.subprocess.starts) == 1
        ctx.clock.advance(1)
        assert (await generate(p)).finish == "stop"
        assert (await profile_status(p))["environment"] == "verified"
    finally:
        await p.stop()


@pytest.mark.parametrize("failure", [None, "session_leaked", "container_cleanup"])
async def test_check_uses_separate_server(tmp_path, failure):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    try:
        (main,) = ctx.subprocess.servers
        ctx.subprocess.leak = failure == "session_leaked"
        ctx.subprocess.failed_cleanup = failure == "container_cleanup"
        job = asyncio.create_task(checks.checkpoint(ctx, resolved(), "test", "fictional"))
        for _ in range(300):
            await ctx.clock.advance_and_drain(0.1)
            if job.done():
                break
        assert job.done()
        report = job.result()
        assert report["passed"] is (failure is None), report
        if failure:
            assert report["failed_step"] == 8 and report["code"] == failure
        assert report["startup_median_ms"] >= 0
        ctx.subprocess.failed_cleanup = False
        assert len(report["calls"]) == 11
        assert all(
            e["mode"] == "resident" and "item_types" in e and "startup_warnings" in e
            for e in report["calls"]
        )
        _, other = ctx.subprocess.servers
        assert other.closed and not main.closed
        assert other.injected and other.injected not in str(report)
        assert "account/rateLimits/read" not in other.methods and not main.turns
        assert len(other.turns) == 11 and not other.threads
    finally:
        await p.stop()


async def test_recover_after_cleanup_failure(tmp_path):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    try:
        docker = ctx.subprocess
        docker.failed_cleanup = True
        docker.servers[0].mode = "exit"
        assert (await generate(p)).error.code == "unavailable"
        await spin(p.backend.resident.ready.is_set)
        docker.failed_cleanup = False
        await ctx.clock.advance_and_drain(299)
        assert (await generate(p)).error.code == "unavailable"
        assert len(docker.servers) == 1
        ctx.clock.advance(1)
        assert (await generate(p)).finish == "stop"
        assert len(docker.servers) == 2 and docker.kills[0] == docker.kills[1]
    finally:
        await p.stop()


async def test_parallel_correlates_out_of_order(tmp_path):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    try:
        (srv,) = ctx.subprocess.servers
        srv.mode = "hold"
        a = asyncio.create_task(generate(p))
        await spin(lambda: len(srv.turns) == 1)
        b = asyncio.create_task(generate(p))
        await spin(lambda: len(srv.turns) == 2)
        srv.complete(srv.turns[1][0], "second")
        srv.complete(srv.turns[0][0], "first")
        assert (await a).text == "first" and (await b).text == "second"
        assert not srv.threads
    finally:
        await p.stop()
