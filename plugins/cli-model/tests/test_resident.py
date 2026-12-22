"""Offline B23d acceptance: a scripted Docker process speaks line-delimited v2 RPC."""

import asyncio
import importlib.util
import json
import re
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
        self.stable = {}
        self.history = {}
        self.deleted = []
        self.injects = []
        self.opening = asyncio.Event()
        self.resume = asyncio.Event()
        self.closed = False
        self.started = asyncio.Event()
        self.interrupted = asyncio.Event()
        self.turns = []
        self.injected = None
        self.counter = 0
        self.returncode = None
        self.mode = getattr(docker, "mode", "ok")
        self.loaded = []
        self.codes = {}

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
        self.notify(k, "turn/completed", turn=dict(id=self.history[k][-1]["id"], status=status))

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
            assert not p["dynamicTools"] and p["approvalPolicy"] == "never"
            assert p["sandbox"] == "read-only" and "serviceTier" not in p
            self.counter += 1
            k = f"t{self.counter}"
            self.threads[k] = p
            self.stable[k] = []
            self.history[k] = []
            self.opening.set()
            if self.mode == "opening" and k == "t1":
                await self.resume.wait()
            path = codex.HOME + ("/tmp/" if self.mode == "unsafe" else "/sessions/") + k
            reply(
                thread=dict(
                    id=k,
                    ephemeral=p["ephemeral"],
                    historyMode=p.get("historyMode"),
                    path=None if p["ephemeral"] or self.mode == "null" else path,
                ),
                sandbox=dict(type="readOnly"),
                model=p["model"],
                approvalPolicy="never",
                serviceTier=None,
            )
        elif m == "thread/unsubscribe":
            reply(status="unsubscribed")
        elif m == "thread/delete":
            if self.threads[k]["ephemeral"]:
                self.emit(id=event["id"], error=dict(code=-32_600, message="not persisted"))
                return
            self.deleted.append(k)
            del self.threads[k], self.stable[k], self.history[k]
            if self.mode != "no_delete":
                self.notify(k, "thread/deleted")
            reply()
        elif m == "thread/read":
            path = codex.HOME + "/sessions/" + k
            if self.mode == "read_null":
                path = None
            if self.mode == "read_other":
                path = "/other/file"
            reply(thread=dict(id=k, path=path))
        elif m == "thread/revert":
            ids = [row["id"] for row in self.history[k]]
            self.history[k] = self.history[k][: ids.index(p["beforeTurnId"])]
            reply(thread=dict(id=k, turns=[]))
        elif m == "thread/turns/list":
            reply(data=self.history[k], nextCursor="extra" if self.mode == "bad_turns" else None)
        elif m == "thread/items/list":
            reply(data=[item for row in self.history[k] for item in row["input"]], nextCursor=None)
        elif m == "thread/loaded/list":
            self.loaded.append(list(self.threads))
            extra = ["unexpected"] if self.mode == "extra" + str(len(self.loaded)) else []
            reply(data=list(self.threads) + extra, nextCursor=None)
        elif m == "thread/inject_items":
            self.stable[k].extend(p["items"])
            for item in p["items"]:
                for part in item["content"]:
                    self.codes.update(
                        re.findall("虚构编号 ([AD]) 为 ([a-f0-9]+)", part.get("text", ""))
                    )
            self.injects.append((k, p["items"]))
            self.injected = next((v["text"] for v in p["items"][0]["content"] if "text" in v), "")
            reply()
        elif m == "turn/interrupt":
            assert p["turnId"] == self.history[k][-1]["id"]
            self.interrupted.set()
            if self.mode == "race":
                self.emit(id=event["id"], error=dict(message="already completed"))
                self.complete(k)
                return
            reply()
            if self.mode != "stuck":
                self.complete(k, status="interrupted")
        elif m == "turn/start":
            t = self.threads[k]
            self.turns.append((k, p, t))
            self.history[k].append(
                dict(id="turn_" + k + "_" + str(len(self.turns)), input=p["input"])
            )
            self.started.set()
            assert p.get("effort") == "low"
            invalid = p["model"].startswith("gpt-invalid-")
            if self.mode == "full":
                self.emit(id=event["id"], error=dict(message="ENOSPC"))
                return
            if self.mode in ERRORS:
                self.emit(id=event["id"], error=dict(message=ERRORS[self.mode]))
                return
            if self.mode in ("moderation_blocked", "safety_violation", "content_policy_violation"):
                self.emit(id=event["id"], error=dict(code=self.mode, message="fixture"))
                return
            if self.mode == "refused_rpc":
                self.emit(id=event["id"], error=dict(code="content_filter", message="fixture"))
                return
            if self.mode == "refused_item":
                self.notify(k, "item/completed", item=dict(type="refusal"))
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
            reply(turn=dict(id=self.history[k][-1]["id"]))
            self.notify(k, "turn/started", turn=dict(id=self.history[k][-1]["id"]))
            if self.mode == "late_warning":
                self.notify(
                    k,
                    "item/completed",
                    item=dict(type="error", message=next(iter(codex.STARTUP_WARNINGS))),
                )
            if self.mode == "empty":
                self.notify(
                    k, "turn/completed", turn=dict(id=self.history[k][-1]["id"], status="completed")
                )
                return
            if self.mode == "mismatch":
                self.notify(k, "turn/completed", turn=dict(id="wrong", status="completed"))
                return
            self.notify(k, "item/started", item=dict(type="userMessage"))
            prompt = p["input"][-1]["text"]
            if self.mode in ("hold", "stuck", "race") or "一百种" in prompt:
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
                if target and len(p["outputSchema"]["properties"]["result"]["anyOf"]) > 1:
                    r = dict(type="tool_calls", calls=[dict(name=target, arguments='{"value":1}')])
                if self.mode in ("select", "crop"):
                    r = dict(
                        type="image_reply", images=[8] if self.mode == "select" else [8, 3], text=""
                    )
                text = json.dumps(dict(result=r))
            elif len(p["input"]) == 3:
                assert all(x["url"].startswith("data:image/png;base64,") for x in p["input"][:2])
                text = "red AZ blue BY"
            elif self.injected and self.docker.leak:
                text = self.injected
            if "虚构编号 A 和 D" in prompt or "虚构编号 B 和 D" in prompt:
                self.codes.update(re.findall("虚构编号 (B) 为 ([a-f0-9]+)", prompt))
                text = self.codes["D"] if self.codes["D"] in str(self.stable[k]) else "unknown"
                if self.mode == "leak_a" and "A 和 D" in prompt:
                    text += self.codes["A"]
                if self.mode == "leak_b" and "B 和 D" in prompt:
                    text += self.codes["B"]
                if self.mode == "absent" or (self.mode == "absent10" and "B 和 D" in prompt):
                    text = "unknown"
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
        self.missing = None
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
        for directory in ("sessions", "archived_sessions", "thread-writer-locks", "tmp"):
            size = 256 if directory == "sessions" else 64
            assert f"{codex.HOME}/{directory}:rw,mode=1777,size={size}m" in args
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
            tmpfs = {
                codex.HOME + "/" + f: "rw"
                for f in ("sessions", "archived_sessions", "thread-writer-locks", "tmp")
                if f != self.missing
            }
            assert ".HostConfig.Tmpfs" in str(args)
            return resp(
                json.dumps(mounts)
                + "\n"
                + self.ctx.clock.now().isoformat()
                + "\n"
                + json.dumps(tmpfs)
            )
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


def test_session_limits_and_fingerprint():
    def fp(**kw):
        return checks.fingerprint(resolved(**kw), "fixture", VERSION, IMAGE)

    assert fp() != fp(sessions=True)
    assert fp() == fp(sessions=False)
    for key, (default, lo, hi) in checks.SESSION_LIMITS.items():
        assert resolved()[key] == default
        for n in [lo, hi]:
            assert schema.is_valid(config(**{key: n}))
            assert fp(sessions=True, **{key: n}) == fp(sessions=True)
        for n in [lo - 1, hi + 1, True]:
            assert not schema.is_valid(config(**{key: n}))
            with pytest.raises(ValueError):
                resolved(**{key: n})
        with pytest.raises(ValueError):
            resolved(resident=False, **{key: default})
        assert not schema.is_valid(config(resident=False, **{key: default}))
    for val in [False, True]:
        with pytest.raises(ValueError):
            resolved(resident=False, sessions=val)
        assert not schema.is_valid(config(resident=False, sessions=val))
    for n in [float("inf"), float("nan")]:
        with pytest.raises(ValueError):
            resolved(session_cap_ratio=n)


def message(text, role="user", **kw):
    return ChatMessage(role=role, parts=[TextPart(text=text)], **kw)


def chat(ctx, *history, key="scope-fixture", epoch="initial", head="rule", tail="state", **kw):
    from clytie.sdk.types import ModelSession

    rows = [message(head, "system"), *(message(m) if isinstance(m, str) else m for m in history)]
    session = ModelSession(key=key, epoch=epoch, head_count=1, stable_count=len(rows))
    return sample_request(ctx.clock).model_copy(
        update=dict(session=session, messages=[*rows, message(tail, "system")], **kw)
    )


def logged(ctx):
    return [fields for _, tag, fields in ctx.log.entries if tag == "cli_model.call"][-1]


@pytest.mark.parametrize("sessions", [False, True])
async def test_one_shot_delete_and_path(tmp_path, sessions):
    ctx = await context(tmp_path, sessions=sessions, max_sessions=1)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        for mode in ["ok", "null"]:
            srv.mode = mode
            assert (await generate(p, None if sessions else chat(ctx, "fixture"))).finish == "stop"
            assert not srv.threads and "session" not in logged(ctx)
        assert srv.deleted == ["t1", "t2"]
        assert all(not t["ephemeral"] for _, _, t in srv.turns)
        srv.mode = "unsafe"
        assert (await generate(p, chat(ctx, "fixture"))).error.code == "unavailable"
        assert srv.deleted[-1] == "t3" and len(srv.turns) == 2
        await spin(lambda: srv.closed)
        assert p.backend.resident.reason == "protocol_error"
    finally:
        await p.stop()


@pytest.mark.parametrize("missing", ["sessions", "archived_sessions", "thread-writer-locks", "tmp"])
async def test_missing_tmpfs(tmp_path, missing):
    ctx = await context(tmp_path)
    ctx.subprocess.missing = missing
    p = await boot(ctx)
    try:
        assert p.backend.resident.connection is None
        report = await checks.checkpoint(ctx, resolved(), "test", "fictional")
        assert report["code"] == "missing_mount"
        assert "missing_mount" in str(ctx.log.entries)
        assert all(s.closed and not s.methods for s in ctx.subprocess.servers)
    finally:
        await p.stop()


@pytest.mark.parametrize("mode", ["no_delete", "full"])
async def test_fail_closed(tmp_path, mode):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        srv.mode = mode
        job = asyncio.create_task(generate(p))
        await spin(srv.started.is_set)
        if mode == "no_delete":
            await spin(lambda: bool(srv.deleted))
            await ctx.clock.advance_and_drain(6)
        await spin(job.done)
        assert job.result().error.code == "unavailable"
        await spin(lambda: srv.closed)
        assert p.backend.resident.reason == "protocol_error"
    finally:
        await p.stop()


@pytest.mark.parametrize(
    ("before", "after", "reason", "added"),
    [
        ("abc", "bcd", None, "d"),
        ("abc", "abcde", None, "de"),
        ("", "abc", None, "abc"),
        ("abb", "bbc", None, "c"),
        ("abc", "xyz", "mismatch", "xyz"),
        ("abc", "axc", "mismatch", "axc"),
    ],
)
async def test_stable_window(tmp_path, before, after, reason, added):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        assert (await generate(p, chat(ctx, *before, tail="continuation-fixture"))).finish == "stop"
        assert logged(ctx)["session"] == "new"
        assert (await generate(p, chat(ctx, *after))).finish == "stop"
        k = srv.turns[-1][0]
        assert logged(ctx).get("session_reason") == reason
        assert logged(ctx)["session"] == ("rebuilt" if reason else "continued")
        assert (k == "t1") == (reason is None)
        assert len(srv.threads) == 1
        assert "continuation-fixture" not in str(srv.history[k])
        assert [r["content"][0]["text"] for r in srv.injects[-1][1]] == [
            "[user] " + c for c in added
        ]
        assert srv.turns[-1][1]["input"] == [dict(type="text", text="[system] state")]
        if not reason:
            assert srv.methods[-3:] == ["thread/revert", "thread/inject_items", "turn/start"]
        for private in ["scope-fixture", "continuation-fixture", k, "initial"]:
            assert private not in str(logged(ctx))
    finally:
        await p.stop()


async def test_keys_config_epoch_and_cap(tmp_path):
    ctx = await context(tmp_path, sessions=True, session_cap_ratio=1, session_max_chars=10_000)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        for req, reason in [
            (chat(ctx, "a", "b"), None),
            (chat(ctx, "c", key="other"), None),
            (chat(ctx, "b"), "cap"),
            (chat(ctx, "b", epoch="next"), "epoch"),
            (chat(ctx, "b", head="other", epoch="next"), "config"),
            (chat(ctx, "b", "d" * 10_000, head="other", epoch="next"), "cap"),
        ]:
            assert (await generate(p, req)).finish == "stop"
            assert logged(ctx).get("session_reason") == reason
        assert set(srv.threads) == {"t2", "t6"}
        assert srv.deleted == ["t1", "t3", "t4", "t5"]
        await generate(p, chat(ctx, "c", "tail", key="other"))
        assert srv.turns[-1][0] == "t2"
    finally:
        await p.stop()


async def test_tool_rounds_images_and_replay(tmp_path):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    specs = [ToolSpec(name="echo", description="fixture", when_not_to_use="none", parameters={})]
    try:
        req = chat(ctx, "same", tools=specs, tail="echo please")
        turn = await generate(p, req)
        assert turn.finish == "tool_calls"
        ref = await ctx.asset_writer.put(b"abc", "image/png", "fixture")
        image = ChatMessage(role="user", parts=[ImagePart(asset=ref)])
        extra = [
            ChatMessage(role="assistant", tool_calls=turn.tool_calls),
            message("result-only", "tool", tool_call_id=turn.tool_calls[0].call_id),
            image,
        ]
        follow = req.model_copy(update=dict(messages=[*req.messages, *extra], callable_tools=[]))
        assert (await generate(p, follow)).finish == "stop"
        payload = srv.turns[-1][1]
        assert "echo please" not in str(payload) and "result-only" in str(payload)
        assert "data:image/png" in str(payload) and "echo" not in str(payload["outputSchema"])
        assert "thread/revert" not in srv.methods
        # An intervening call handled by another backend is absent on this server.
        replay = follow.model_copy(update=dict(messages=[*follow.messages, *extra[:2]]))
        await generate(p, replay)
        assert len(srv.history["t1"]) == 1 and logged(ctx)["session"] == "continued"
        assert str(srv.turns[-1][1]).count("result-only") == 2
        assert "echo please" in str(srv.turns[-1][1]) and len(srv.injects) == 1
        await generate(p, chat(ctx, "same", tools=specs, callable_tools=[]))
        assert logged(ctx)["session"] == "continued"
        assert len(srv.history["t1"]) == 1 and "result-only" not in str(srv.history)
        await generate(p, chat(ctx, image, tools=specs))
        assert logged(ctx)["session_reason"] == "mismatch"
        assert "input_image" in str(srv.stable)
        await generate(p, chat(ctx, image))
        assert logged(ctx)["session_reason"] == "config"
    finally:
        await p.stop()


async def test_idle_lru_rotation(tmp_path):
    ctx = await context(tmp_path, sessions=True, max_sessions=2, session_idle_minutes=1)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        for key in ["first", "second", "first", "third"]:
            await generate(p, chat(ctx, "a", key=key))
            await ctx.clock.advance_and_drain(1)
        assert srv.deleted == ["t2"]
        await ctx.clock.advance_and_drain(61)
        await spin(lambda: not srv.threads)
        await generate(p, chat(ctx, "a", key="third"))
        assert logged(ctx)["session_reason"] == "idle"
        await ctx.clock.advance_and_drain(6 * 3600)
        await spin(lambda: len(ctx.subprocess.servers) > 1)
        await spin(p.backend.resident.ready.is_set)
        await generate(p, chat(ctx, "a", key="third"))
        assert logged(ctx)["session"] == "new" and srv.closed
    finally:
        await p.stop()


@pytest.mark.parametrize("case", ["opening", "race", "deadline", "cli_failed"])
async def test_discard_only_failed_thread(tmp_path, case):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        srv.mode = case if case != "deadline" else "hold"
        token = CancelToken()
        job = asyncio.create_task(generate(p, chat(ctx, "fixture"), token))
        if case == "opening":
            await spin(srv.opening.is_set)
            token.cancel()
            await ctx.clock.drain()
            srv.resume.set()
        elif case == "race":
            await spin(srv.started.is_set)
            await ctx.clock.drain()
            token.cancel()
        elif case == "deadline":
            await spin(srv.started.is_set)
            await ctx.clock.advance_and_drain(61)
        await spin(job.done)
        assert job.result().finish not in ("stop", "tool_calls")
        assert srv.deleted == ["t1"] and not srv.closed
        srv.mode = "ok"
        await generate(p, chat(ctx, "fixture"))
        assert logged(ctx)["session_reason"] == "error"
        assert srv.turns[-1][0] == "t2"
    finally:
        await p.stop()


@pytest.mark.parametrize(
    ("mode", "step", "code"),
    [
        ("ok", None, None),
        ("read_null", 8, "session_mismatch"),
        ("read_other", 8, "session_mismatch"),
        ("leak_a", 9, "session_leaked"),
        ("leak_b", 10, "temp_leaked"),
        ("absent", 9, "session_unverified"),
        ("absent10", 10, "session_unverified"),
        ("extra1", 8, "session_mismatch"),
        ("extra2", 9, "session_mismatch"),
        ("extra3", 10, "session_mismatch"),
        ("extra4", 10, "session_mismatch"),
        ("wrong9", 9, "session_mismatch"),
        ("wrong10", 10, "session_mismatch"),
        ("bad_turns", 10, "session_mismatch"),
    ],
)
async def test_retention_controls(tmp_path, monkeypatch, mode, step, code):
    ctx = await context(tmp_path, sessions=True)
    ctx.subprocess.mode = mode
    original = checks.Resident.call

    async def call(self, *args, **kw):
        result = await original(self, *args, **kw)
        if mode == "wrong" + str(args[6]["step"]):
            args[6]["session"] = "new"
        return result

    monkeypatch.setattr(checks.Resident, "call", call)
    job = asyncio.create_task(checks.checkpoint(ctx, resolved(sessions=True), "test", "fictional"))
    for _ in range(500):
        await ctx.clock.advance_and_drain(0.1)
        if job.done():
            break
    assert job.done()
    report = job.result()
    assert (report.get("failed_step"), report.get("code")) == (step, code), report
    (srv,) = ctx.subprocess.servers
    assert len(srv.turns) == len(report["calls"]) <= 13
    assert srv.closed and not srv.threads
    assert not any(secret in str(report) + str(ctx.log.entries) for secret in srv.codes.values())
    if step is None:
        assert report["passed"] and len(srv.turns) == 13
        key = srv.turns[-1][0]
        assert srv.loaded == [[], [key], [], []]
        assert srv.turns[-2][0] == key
        assert srv.methods.count("thread/revert") == 1
        assert len(srv.deleted) == 14


async def test_fake_release_contract(tmp_path):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    conn = p.backend.resident.connection
    from_module = sys.modules[SPEC.name + ".app_server"]
    try:
        key = await p.backend.resident.seed(conn, "fictional", "fixture", "hidden-fixture")
        assert (await conn.rpc("thread/items/list", threadId=key))["data"] == []
        assert (await conn.rpc("thread/turns/list", threadId=key))["data"] == []
        await conn.rpc("thread/unsubscribe", threadId=key)
        assert key in await conn.loaded()
        await p.backend.resident.drop(conn, key)
        assert not await conn.loaded()
        reply = await conn.rpc(
            "thread/start",
            ephemeral=True,
            dynamicTools=[],
            model="fictional",
            approvalPolicy="never",
            sandbox="read-only",
        )
        temporary = reply["thread"]["id"]
        with pytest.raises(from_module.Rejection):
            await conn.rpc("thread/delete", threadId=temporary)
        assert temporary in await conn.loaded()
    finally:
        await p.stop()


async def test_continuation_removed_before_next_reply(tmp_path):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        truncated = "fictional speaker at noon " + "x" * 72
        req = chat(ctx, truncated)
        rows = [*req.messages[:-1], message("续文：temporary-fictional"), req.messages[-1]]
        await generate(p, req.model_copy(update={"messages": rows}))
        assert "temporary-fictional" in str(srv.history) and "temporary-fictional" not in str(
            srv.stable
        )
        await generate(p, chat(ctx, truncated, "next"))
        assert "temporary-fictional" not in str(srv.history)
        assert logged(ctx)["session"] == "continued"
        assert str(srv.stable).count(truncated) == 1
        await generate(p, chat(ctx, truncated.replace("noon", "morning"), "next"))
        assert logged(ctx)["session_reason"] == "mismatch"
    finally:
        await p.stop()


async def test_bad_input_discards_session(tmp_path):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        req = chat(ctx, "one")
        await generate(p, req)
        bad = req.model_copy(update=dict(messages=[message("not a header"), *req.messages[1:]]))
        assert (await generate(p, bad)).error.code == "invalid_request"
        assert srv.deleted == ["t1"]
        await generate(p, req)
        assert logged(ctx)["session_reason"] == "error"
    finally:
        await p.stop()


async def test_busy_session_does_not_mix_parallel_keys(tmp_path):
    ctx = await context(tmp_path, sessions=True, max_sessions=2)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        srv.mode = "hold"
        job = asyncio.create_task(generate(p, chat(ctx, "first")))
        await spin(srv.started.is_set)
        assert (await generate(p, chat(ctx, "conflict"))).error.code == "busy"
        srv.mode = "ok"
        assert (await generate(p, chat(ctx, "second", key="other"))).finish == "stop"
        srv.complete("t1")
        assert (await job).finish == "stop"
        assert "second" not in str(srv.stable["t1"]) and "first" not in str(srv.stable["t2"])
    finally:
        await p.stop()


async def selection(ctx):
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (5, 5)).save(out, "PNG")
    ref = await ctx.asset_writer.put(out.getvalue(), "image/png", "fixture")
    image = ChatMessage(role="user", parts=[ImagePart(asset=ref)])
    return chat(ctx, image, reply_image_candidates=[dict(number=8, image_index=1)])


SELECTED = '{"result":{"type":"image_reply","images":[8],"text":""}}'


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize(
    "event,expected,reason",
    [
        ("partial", "unavailable", "exit"),
        ("valid", "unavailable", "exit"),
        ("invalid", "invalid_response", "exit"),
        ("refusal", "invalid_response", "exit"),
        ("refusal_tool", "invalid_response", "tool_activity"),
        ("blocked_tool", "invalid_response", "tool_activity"),
        ("tool", "tool_activity", "tool_activity"),
        ("filter_disk", "invalid_response", "protocol_error"),
        ("disk", "unavailable", "protocol_error"),
    ],
)
async def test_selection_before_service_failure(tmp_path, retain, event, expected, reason):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    try:
        job = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(srv.started.is_set)
        key = srv.turns[0][0]
        tid = srv.history[key][-1]["id"]
        if event in ("refusal", "refusal_tool"):
            srv.notify(key, "item/updated", turnId=tid, item=dict(type="refusal"))
        if event.endswith("tool"):
            item = dict(type="commandExecution")
            if event == "blocked_tool":
                item["error"] = dict(code="content_filter")
            srv.notify(key, "item/started", item=item)
            if event == "blocked_tool":
                srv.complete(key, SELECTED)
        elif event.endswith("disk"):
            error = dict(message="ENOSPC", code="content_filter" if event == "filter_disk" else -1)
            srv.notify(key, "turn/completed", turn=dict(id=tid, status="failed", error=error))
        else:
            if event == "partial":
                srv.notify(key, "item/completed", item=dict(type="agentMessage", text="{"))
            elif event in ("valid", "invalid"):
                srv.complete(key, SELECTED if event == "valid" else "{")
            srv.out.put_nowait(None)
        result = await job
        assert result.error.code == expected
        assert not result.tool_calls and not result.reply_images
        await spin(p.backend.resident.ready.is_set)
        assert srv.closed and p.backend.resident.reason == reason
        assert len(ctx.subprocess.servers) == 2
    finally:
        await p.stop()


def pause_join(monkeypatch, name, count):
    """Keep the real gather cancellable at a specific task join."""
    joining = asyncio.Event()
    gather = asyncio.gather

    def hold(*tasks, **kwargs):
        if len(tasks) == count and isinstance(tasks[0], asyncio.Task):
            if tasks[0].get_coro().__qualname__ == name:
                assert tasks[0].done()
                joining.set()
                return gather(*tasks, asyncio.Event().wait(), **kwargs)
        return gather(*tasks, **kwargs)

    monkeypatch.setattr(asyncio, "gather", hold)
    return joining


@pytest.mark.parametrize("signal", ["cancelled", "deadline", "caller"])
async def test_cancel_joining_start_releases_thread(tmp_path, monkeypatch, signal):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    conn = p.backend.resident.connection
    token = CancelToken()
    req = await selection(ctx)
    try:
        joining = pause_join(monkeypatch, "Connection.rpc", 1)
        job = asyncio.create_task(generate(p, req, token))
        await spin(joining.is_set)
        assert conn.turns["t1"].completed
        if signal == "caller":
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        else:
            if signal == "deadline":
                ctx.clock.set(req.budget.deadline)
            else:
                token.cancel()
            assert (await job).finish == signal
        assert srv.deleted == ["t1"] and not await conn.loaded()
        assert not (conn.dead or conn.threads or conn.turns or conn.pending or conn.deleting)
        assert not p.backend.resident.active
    finally:
        await p.stop()


@pytest.mark.parametrize(
    "signal", ["cancelled", "deadline", "caller", "error", "success", "replace"]
)
async def test_retention_until_handoff(tmp_path, monkeypatch, signal):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    resident = p.backend.resident
    conn = resident.connection
    ready, resume = asyncio.Event(), asyncio.Event()
    invoke = p.backend.invoke

    async def hold_answer(*args, **kwargs):
        result = await invoke(*args, **kwargs)
        assert list(result.reply_images) == [8]
        ready.set()
        await resume.wait()
        if signal == "error":
            raise RuntimeError("fixture")
        return result

    req = await selection(ctx)
    token = CancelToken()
    try:
        monkeypatch.setattr(p.backend, "invoke", hold_answer)
        job = asyncio.create_task(generate(p, req, token))
        await spin(ready.is_set)
        monkeypatch.setattr(p.backend, "invoke", invoke)
        if signal == "replace":
            conn.fail("exit")
            await spin(resident.ready.is_set)
            assert resident.connection is not conn
            srv = ctx.subprocess.servers[-1]
            srv.mode = "select"
            assert (await generate(p, req)).finish == "stop"
        if signal == "success":
            competing = await generate(p, req)
            resume.set()
            assert (await job).finish == "stop"
            token.cancel()
            assert competing.error and competing.error.code == "busy"
        elif signal in ("caller", "replace"):
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        elif signal == "error":
            resume.set()
            with pytest.raises(RuntimeError, match="fixture"):
                await job
        else:
            if signal == "deadline":
                ctx.clock.set(req.budget.deadline)
            else:
                token.cancel()
            assert (await job).finish == signal
        keep = signal in ("success", "replace")
        assert srv.deleted == ([] if keep else ["t1"])
        assert await resident.connection.loaded() == ({"t1"} if keep else set())
        assert not (resident.active or conn.pending or conn.turns or conn.deleting)
        assert (await generate(p, await selection(ctx))).finish == "stop"
        assert logged(ctx)["session"] == ("continued" if keep else "rebuilt")
        assert srv.turns[-1][0] == ("t1" if keep else "t2")
    finally:
        resume.set()
        await p.stop()


@pytest.mark.parametrize("reply", ["refusal", "success", "network", "stale", "none"])
async def test_selection_write_fails_after_reply(tmp_path, monkeypatch, reply):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    conn = p.backend.resident.connection
    write = srv.write

    async def broken(line):
        rpc = json.loads(line)
        if rpc["method"] != "turn/start":
            return await write(line)
        key = rpc["id"]
        if reply == "stale":
            srv.emit(id=key - 1, error=dict(code="content_filter"))
        elif reply == "success":
            srv.emit(id=key, result=dict(turn=dict(id="current")))
        elif reply != "none":
            code = "content_filter" if reply == "refusal" else "transient"
            srv.emit(id=key, error=dict(code=code))
        await spin(srv.out.empty)
        assert conn.pending[key].done() == (reply not in ("none", "stale"))
        raise BrokenPipeError

    monkeypatch.setattr(srv, "write", broken)
    try:
        result = await generate(p, await selection(ctx))
        assert result.error.code == ("invalid_response" if reply == "refusal" else "unavailable")
        assert not result.reply_images and not result.tool_calls
        assert conn.dead and not conn.pending and p.backend.resident.reason == "exit"
    finally:
        await p.stop()


@pytest.mark.parametrize("notification", [False, True])
async def test_queued_start_cannot_receive_refusal(tmp_path, monkeypatch, notification):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    resident = p.backend.resident
    conn = resident.connection
    thread = resident.thread
    queued = []

    async def hold_writer(*args):
        key = await thread(*args)
        await conn.writer.acquire()
        queued.append(conn.seq + 1)
        return key

    monkeypatch.setattr(resident, "thread", hold_writer)
    try:
        job = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(lambda: queued and conn.seq == queued[0])
        assert not srv.turns
        if notification:
            srv.notify("t1", "item/completed", item=dict(type="refusal"))
        else:
            srv.emit(id=queued[0], error=dict(code="content_filter"))
        await spin(srv.out.empty)
        conn.writer.release()
        result = await job
        if notification:
            assert result.error.code == "unavailable" and conn.dead
        else:
            assert list(result.reply_images) == [8] and not conn.dead
        assert not conn.pending
    finally:
        await p.stop()


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize(
    "event,expected",
    [
        ("refusal", "invalid_response"),
        ("invalid", "invalid_response"),
        ("partial", "unavailable"),
        ("valid", "unavailable"),
        ("conflict", "unavailable"),
    ],
)
async def test_incomplete_start_ack(tmp_path, monkeypatch, retain, event, expected):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    conn = p.backend.resident.connection
    write = srv.write

    async def respond(line):
        rpc = json.loads(line)
        if rpc["method"] != "turn/start":
            return await write(line)
        key = rpc["params"]["threadId"]
        srv.history[key].append(dict(id="current"))
        srv.notify(key, "turn/started", turn=dict(id="current"))
        if event == "refusal":
            srv.notify(key, "error", turnId="current", error=dict(code="content_filter"))
        elif event == "partial":
            srv.notify(key, "item/completed", item=dict(type="agentMessage", text="{"))
        else:
            srv.complete(key, SELECTED if event == "valid" else "{")
        await spin(srv.out.empty)
        srv.emit(id=rpc["id"], result=dict(turn={"id": "other"} if event == "conflict" else {}))

    monkeypatch.setattr(srv, "write", respond)
    try:
        result = await generate(p, await selection(ctx))
        assert result.error.code == expected
        assert not result.reply_images and not result.tool_calls
        assert conn.dead and p.backend.resident.reason == "protocol_error"
    finally:
        await p.stop()


async def test_handoff_join_cancelled(tmp_path, monkeypatch):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    try:
        req = await selection(ctx)
        with monkeypatch.context() as patch:
            joining = pause_join(patch, "Model.invoke", 3)
            job = asyncio.create_task(generate(p, req))
            await spin(joining.is_set)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        assert srv.deleted == ["t1"]
        assert (await generate(p, req)).finish == "stop"
        assert logged(ctx)["session"] == "rebuilt"
    finally:
        await p.stop()


@pytest.mark.parametrize("first", ["notification", "reply"])
@pytest.mark.parametrize("both", [False, True])
async def test_cancel_during_delete_confirmation(tmp_path, monkeypatch, first, both):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    conn = p.backend.resident.connection
    write = srv.write
    emit = srv.emit
    delayed = []

    def hold_confirmation(**event):
        kind = "reply" if "id" in event else "notification"
        if kind != first:
            delayed.append(event)
        else:
            emit(**event)

    async def respond(line):
        if json.loads(line)["method"] == "thread/delete":
            monkeypatch.setattr(srv, "emit", hold_confirmation)
        await write(line)

    monkeypatch.setattr(srv, "write", respond)
    try:
        token = CancelToken()
        job = asyncio.create_task(generate(p, await selection(ctx), token))
        await spin(lambda: delayed and srv.out.empty())
        if both:
            token.cancel()
            await ctx.clock.drain()
            assert not job.done()
        job.cancel()
        await ctx.clock.drain()
        assert not job.done() and "t1" in conn.deleting and "t1" in conn.threads
        emit(**delayed.pop())
        with pytest.raises(asyncio.CancelledError):
            await job
        assert srv.deleted == ["t1"]
        assert not (conn.dead or conn.threads or conn.turns or conn.pending or conn.deleting)
    finally:
        await p.stop()


@pytest.mark.parametrize("fault", ["exit", "disk"])
async def test_start_refusal_already_delivered(tmp_path, monkeypatch, fault):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    write = srv.write

    async def reject_start(line):
        rpc = json.loads(line)
        if rpc["method"] != "turn/start":
            return await write(line)
        message = "ENOSPC" if fault == "disk" else "fixture"
        srv.emit(id=rpc["id"], error=dict(code="content_filter", message=message))
        if fault == "exit":
            srv.out.put_nowait(None)

    monkeypatch.setattr(srv, "write", reject_start)
    try:
        result = await generate(p, await selection(ctx))
        assert result.error.code == "invalid_response"
        assert p.backend.resident.reason == ("exit" if fault == "exit" else "protocol_error")
    finally:
        await p.stop()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("previous", "unavailable"),
        ("current", "invalid_response"),
        ("unnumbered", "invalid_response"),
        ("conflict", "unavailable"),
        ("nested", "unavailable"),
        ("mismatched_start", "unavailable"),
        ("early_then_exit", "invalid_response"),
        ("early_then_rpc", "invalid_response"),
        ("unbound", "unavailable"),
        ("confirmed", "invalid_response"),
        ("duplicate", "invalid_response"),
        ("late_refusal", "invalid_response"),
        ("intermediate", "stop"),
        ("stale_rpc", "stop"),
    ],
)
async def test_selection_on_reused_thread(tmp_path, monkeypatch, case, expected):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    try:
        request = await selection(ctx)
        assert list((await generate(p, request)).reply_images) == [8]
        key = srv.turns[0][0]
        previous = srv.history[key][-1]["id"]
        write = srv.write

        async def second_turn(line):
            rpc = json.loads(line)
            if rpc["method"] != "turn/start":
                return await write(line)
            assert rpc["params"]["threadId"] == key
            current = "second"
            srv.history[key].append(dict(id=current, input=rpc["params"]["input"]))
            if case in ("unbound", "confirmed"):
                srv.notify(key, "item/completed", turnId=current, item=dict(type="refusal"))
                if case == "confirmed":
                    srv.notify(key, "turn/started", turn=dict(id=current))
                srv.emit(id=rpc["id"], result={})
                return
            if case in ("current", "previous", "unnumbered"):
                fields = (
                    {}
                    if case == "unnumbered"
                    else dict(turnId=previous if case == "previous" else current)
                )
                srv.notify(key, "item/completed", item=dict(type="refusal"), **fields)
            if case in ("early_then_exit", "early_then_rpc", "mismatched_start"):
                if case == "early_then_exit":
                    srv.notify(key, "item/completed", item=dict(type="refusal"))
                item = dict(type="refusal" if case == "mismatched_start" else "reasoning")
                srv.notify(key, "item/started", turnId="other", item=item)
                if case == "early_then_rpc":
                    srv.emit(id=rpc["id"], error=dict(code="content_filter"))
                if case != "mismatched_start":
                    srv.out.put_nowait(None)
                    return
            srv.emit(id=rpc["id"], result=dict(turn=dict(id=current)))
            srv.notify(key, "turn/started", turn=dict(id=current))
            if case == "conflict":
                srv.notify(
                    key,
                    "turn/completed",
                    turnId=current,
                    turn=dict(id=previous, status="failed", error=dict(code="content_filter")),
                )
                return
            if case == "nested":
                srv.notify(key, "error", turnId=current, turn=dict(id=previous, status="refusal"))
            if case == "stale_rpc":
                srv.emit(id=rpc["id"], error=dict(code="content_filter"))
            if case == "intermediate":
                srv.notify(key, "item/completed", item=dict(type="agentMessage", text="{"))
            if case == "duplicate":
                srv.complete(key, "{")
            srv.complete(key, SELECTED)
            if case == "late_refusal":
                srv.notify(key, "error", turnId=current, error=dict(code="safety_violation"))

        monkeypatch.setattr(srv, "write", second_turn)
        result = await generate(p, request)
        assert logged(ctx)["session"] == "continued"
        assert (result.error.code if result.error else result.finish) == expected
        assert list(result.reply_images) == ([8] if expected == "stop" else [])
        if expected == "unavailable":
            assert p.backend.resident.reason == "protocol_error"
    finally:
        await p.stop()


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("retain", [False, True])
async def test_neighbour_delete_timeout(tmp_path, retain, refused):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    try:
        selecting = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(srv.started.is_set)
        key = srv.turns[0][0]
        if refused:
            srv.notify(key, "item/completed", item=dict(type="refusal"))
        srv.mode = "no_delete"
        neighbour = asyncio.create_task(generate(p))
        await spin(lambda: bool(srv.deleted))
        assert key not in srv.deleted and not selecting.done()
        await ctx.clock.advance_and_drain(6)
        assert (await neighbour).error.code == "unavailable"
        assert (await selecting).error.code == ("invalid_response" if refused else "unavailable")
        await spin(p.backend.resident.ready.is_set)
        assert srv.closed and p.backend.resident.reason == "protocol_error"
        assert len(ctx.subprocess.servers) == 2 and not p.backend.resident.active
    finally:
        await p.stop()


@pytest.mark.parametrize("mode", ["malformed", "refused_item", "select"])
async def test_selection_with_pending_container_cleanup(tmp_path, monkeypatch, mode):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    resident = p.backend.resident
    try:
        ctx.subprocess.failed_cleanup = True
        srv.mode = mode
        notify = srv.notify

        def omit_deleted(key, method, **params):
            if method != "thread/deleted":
                notify(key, method, **params)

        monkeypatch.setattr(srv, "notify", omit_deleted)
        job = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(lambda: bool(srv.deleted))
        await ctx.clock.advance_and_drain(6)
        result = await job
        assert result.error.code == ("unavailable" if mode == "select" else "invalid_response")
        await spin(resident.ready.is_set)
        assert resident.pending_cleanup and not resident.connection
        ctx.subprocess.failed_cleanup = False
        assert (await generate(p)).error.code == "unavailable"
        await ctx.clock.advance_and_drain(300)
        assert (await generate(p)).finish == "stop"
        assert not resident.pending_cleanup and len(ctx.subprocess.servers) == 2
    finally:
        await p.stop()


@pytest.mark.parametrize("retain", [False, True])
async def test_resident_image_reply_cropped_and_rebuilt(tmp_path, retain):
    from io import BytesIO

    from PIL import Image

    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    try:
        out = BytesIO()
        Image.new("RGB", (5, 5)).save(out, "PNG")
        ref = await ctx.asset_writer.put(out.getvalue(), "image/png", "fixture")
        image = ChatMessage(role="user", parts=[ImagePart(asset=ref)] * 21)
        request = chat(
            ctx,
            image,
            reply_image_candidates=[dict(number=3, image_index=1), dict(number=8, image_index=21)],
        )
        srv.mode = "select"
        for epoch in ("first", "first", "second"):
            current = request.model_copy(
                update={"session": request.session.model_copy(update={"epoch": epoch})}
            )
            result = await generate(p, current)
            assert list(result.reply_images) == [8]
            payload = srv.turns[-1][1]
            options = payload["outputSchema"]["properties"]["result"]["anyOf"]
            choice = options[-1]["properties"]["images"]
            assert choice["items"]["enum"] == [8]
            assert '{"8":20}' in choice["description"]
            if retain:
                assert "可选图号" not in str(payload["input"])
        srv.mode = "crop"
        assert (await generate(p, current)).error.code == "invalid_response"
        srv.mode = "ok"
        assert (await generate(p, chat(ctx, "plain"))).finish == "stop"
        assert "outputSchema" not in srv.turns[-1][1]
        for mode in (
            "refused_item",
            "refused_rpc",
            "moderation_blocked",
            "safety_violation",
            "content_policy_violation",
        ):
            srv.mode = mode
            for candidates in (
                current.reply_image_candidates,
                current.reply_image_candidates[:1],
                current.reply_image_candidates[1:],
            ):
                trial = current.model_copy(update={"reply_image_candidates": candidates})
                assert (await generate(p, trial)).error.code == "invalid_response"
    finally:
        await p.stop()


async def test_single_shot_image_reply_protocol(tmp_path):
    from io import BytesIO

    from PIL import Image

    protocol = sys.modules[SPEC.name + ".protocol"]
    ctx = await context(tmp_path)
    out = BytesIO()
    Image.new("RGB", (4, 4)).save(out, "PNG")
    ref = await ctx.asset_writer.put(out.getvalue(), "image/png", "fixture")
    msg = ChatMessage(role="user", parts=[ImagePart(asset=ref)] * 3)
    req = chat(
        ctx,
        msg,
        reply_image_candidates=[dict(number=n, image_index=i) for i, n in enumerate([2, 8, 3], 1)],
    )
    profile = {**resolved(), "max_images": 2, "output": "text", "errors": []}
    _, images, names = await protocol.prepare(
        req, tmp_path, profile, ctx.assets, CancelToken(), ctx.log
    )
    assert len(images) == 2 and names.images == {8: 1, 3: 2}
    assert "image_reply" in (tmp_path / "schema.json").read_text(encoding="utf8")
    for caption in ("中文🙂", r"\ud800", "\ud800"):
        text = json.dumps(dict(result=dict(type="image_reply", images=[8], text=caption)))
        if caption == "\ud800":
            with pytest.raises(protocol.CheckFailed, match="invalid_response"):
                protocol.answer(text, {}, names)
        else:
            assert protocol.answer(text, {}, names).text == caption
    for numbers in ([8, 3], [8, 2]):
        data = json.dumps(dict(result=dict(type="image_reply", images=numbers, text=""))).encode()
        result = ProcessResult(stdout=data, stderr=b"", returncode=0, truncated=False)
        if 2 in numbers:
            with pytest.raises(protocol.CheckFailed, match="invalid_response"):
                protocol.decode(result, profile, names)
        else:
            assert list(protocol.decode(result, profile, names).reply_images) == [8, 3]


@pytest.mark.parametrize(
    "signal",
    [
        {"type": "refusal"},
        {"type": "error", "error": {"code": "moderation_blocked"}},
        {"type": "error", "error": {"code": "safety_violation"}},
        {"type": "error", "error": {"type": "content_policy_violation"}},
        {"type": "item.completed", "item": {"type": "agent_message", "refusal": "declined"}},
        {"type": "error", "error": {"code": "content_filter"}},
    ],
)
@pytest.mark.parametrize("skipped", [0, 1, 2])
def test_structured_refusal_never_selects_image(signal, skipped):
    protocol = sys.modules[SPEC.name + ".protocol"]
    from clytie.sdk.types import ReplyImageCandidate

    names = protocol.Choices(
        [],
        [
            ReplyImageCandidate(number=8, image_index=1),
            ReplyImageCandidate(number=9, image_index=2),
        ],
        skipped,
    )
    events = [
        {"type": "turn.started"},
        signal,
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": json.dumps(
                    {
                        "result": {"type": "image_reply", "text": "", "images": [8 + skipped]}
                        if skipped < 2
                        else {"type": "reply", "text": "unusable"}
                    }
                ),
            },
        },
        {"type": "turn.completed"},
    ]
    result = ProcessResult(
        stdout="\n".join(map(json.dumps, events)).encode(),
        stderr=b"",
        returncode=0,
        truncated=False,
    )
    with pytest.raises(protocol.CheckFailed, match="invalid_response"):
        protocol.decode(result, resolved(), names)


@pytest.mark.parametrize(
    "reply",
    ["first", "last", "conflict", "missing", "stale", "started_conflict", "started_missing"],
)
async def test_refusal_during_reused_start_write(tmp_path, monkeypatch, reply):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    service = p.backend.resident
    conn = service.connection
    write = srv.write

    async def broken(line):
        rpc = json.loads(line)
        if rpc["method"] != "turn/start":
            return await write(line)
        assert rpc["params"]["threadId"] == "t1"
        rid = rpc["id"]
        response = dict(turn=dict(id="other" if reply.endswith("conflict") else "current"))
        if reply.startswith("started"):
            srv.notify("t1", "turn/started", turn=dict(id="current"))
        if reply == "first":
            srv.emit(id=rid, result=response)
        srv.notify("t1", "item/completed", turnId="current", item=dict(type="refusal"))
        if reply != "first":
            srv.emit(
                id=rid - int(reply == "stale"), result={} if reply.endswith("missing") else response
            )
        await spin(srv.out.empty)
        assert conn.pending[rid].done() == (reply != "stale")
        raise BrokenPipeError

    try:
        req = await selection(ctx)
        assert (await generate(p, req)).reply_images == (8,)
        monkeypatch.setattr(srv, "write", broken)
        turn = await generate(p, req)
        assert conn.dead and service.reason == "exit" and not conn.pending
        assert turn.error.code == (
            "invalid_response" if reply in ("first", "last", "started_missing") else "unavailable"
        )
        assert not turn.reply_images and not turn.tool_calls
    finally:
        await p.stop()


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize(
    "case,code,reason",
    [
        ("invalid", "invalid_response", None),
        ("invalid_exit", "invalid_response", "exit"),
        ("wire", "invalid_response", "protocol_error"),
        ("caption", "invalid_response", None),
        ("item", "invalid_response", "unexpected_error_item"),
        ("valid", "transient", None),
        ("valid_late_error", "transient", None),
        ("valid_exit", "unavailable", "exit"),
        ("failed", "transient", None),
        ("missing", "transient", None),
    ],
)
async def test_selection_across_errors(tmp_path, retain, case, code, reason):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    service = p.backend.resident
    conn = service.connection
    try:
        job = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(srv.started.is_set)
        if case == "item":
            srv.notify("t1", "item/completed", item=dict(type="error", message="fixture"))
        elif case != "valid_late_error":
            srv.notify("t1", "error", willRetry=True, error=dict(message=ERRORS["transient"]))
        bad = SELECTED.replace("[8]", "[8,9]")
        if case == "wire":
            srv.notify("t1", "item/completed", item=dict(type="reasoning", text="\ud800"))
        if case == "caption":
            choice = json.loads(SELECTED)
            choice["result"]["text"] = "\ud800"
            bad = json.dumps(choice)
        if case == "failed":
            srv.notify("t1", "item/completed", item=dict(type="agentMessage", text=bad))
            srv.complete("t1", status="failed")
        elif case == "missing":
            srv.notify(
                "t1",
                "turn/completed",
                turn=dict(id=srv.history["t1"][-1]["id"], status="completed"),
            )
        else:
            srv.complete("t1", SELECTED if case.startswith("valid") else bad)
        if case == "valid_late_error":
            srv.notify(
                "t1",
                "error",
                turnId=srv.history["t1"][-1]["id"],
                error=dict(message=ERRORS["transient"]),
            )
        if case.endswith("_exit"):
            srv.out.put_nowait(None)
        result = await job
        assert result.error.code == code and not result.reply_images
        if case == "caption":
            assert (result.usage.input_tokens, result.usage.output_tokens) == (21, 2)
            assert result.quota and result.quota.windows[0].remaining_ratio == 0.79
        assert service.reason == reason and conn.dead == bool(reason)
        await spin(service.ready.is_set)
        assert not await service.connection.loaded()
    finally:
        await p.stop()


@pytest.mark.parametrize("after_start", [False, True])
async def test_selection_warning_with_refusal(tmp_path, monkeypatch, after_start):
    ctx = await context(tmp_path, sessions=False)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    conn = p.backend.resident.connection
    notify = srv.notify

    def with_warning(key, method, **params):
        if method != "turn/started":
            return notify(key, method, **params)
        warning = next(iter(codex.STARTUP_WARNINGS))
        if not after_start:
            notify(key, "configWarning", message=warning)
        notify(key, method, **params)
        if after_start:
            notify(key, "configWarning", message=warning)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(srv, "notify", with_warning)
            job = asyncio.create_task(generate(p, await selection(ctx)))
            await spin(lambda: "t1" in conn.turns and conn.turns["t1"].started)
            srv.notify("t1", "item/completed", item=dict(type="refusal"))
            srv.complete("t1", SELECTED)
            assert (await job).error.code == "invalid_response"
            assert logged(ctx)["startup_warnings"] == int(not after_start)
        await check_next_selection(ctx, p, conn, after_start)
    finally:
        await p.stop()


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize(
    "items,finish,rebuild",
    [
        ("refusal", "completed", False),
        ("blocked", "completed", False),
        ("blocked_frame", "completed", False),
        ("blocked error", "completed", True),
        ("error refusal", "completed", True),
        ("refusal error", "completed", True),
        ("error", "filtered", True),
        ("error refusal", "network", False),
    ],
)
async def test_refusal_and_connection_health(tmp_path, retain, items, finish, rebuild):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    service = p.backend.resident
    conn = service.connection
    try:
        job = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(lambda: "t1" in conn.turns and conn.turns["t1"].started)
        tid = conn.turns["t1"].id
        for kind in items.split():
            item = dict(type=kind, message="fixture")
            if kind == "blocked":
                item.update(type="error", code="content_filter")
            if kind == "blocked_frame":
                srv.notify(
                    "t1",
                    "item/completed",
                    turnId=tid,
                    code="content_filter",
                    item=dict(type="error"),
                )
            else:
                srv.notify("t1", "item/completed", turnId=tid, item=item)
        if finish == "completed":
            srv.complete("t1", SELECTED)
        else:
            error = (
                dict(code="content_filter", message="fixture")
                if finish == "filtered"
                else dict(message=ERRORS["transient"])
            )
            srv.notify("t1", "turn/completed", turn=dict(id=tid, status="failed", error=error))
        result = await job
        assert result.error.code == "invalid_response" and not result.reply_images
        await check_next_selection(ctx, p, conn, rebuild)
    finally:
        await p.stop()


async def check_next_selection(ctx, p, old, rebuild):
    service = p.backend.resident
    await spin(service.ready.is_set)
    servers = ctx.subprocess.servers
    assert not service.active and not old.turns and not old.pending and not old.deleting
    assert not service.connection.sessions.slots and not await service.connection.loaded()
    assert not service.pending_cleanup
    assert (service.connection is not old) == old.dead == servers[0].closed == rebuild
    assert service.reason == ("unexpected_error_item" if rebuild else None)
    assert [len(s.turns) for s in servers] == ([1, 0] if rebuild else [1])
    servers[-1].mode = "select"
    assert (await generate(p, await selection(ctx))).reply_images == (8,)
    assert [len(s.turns) for s in servers] == ([1, 1] if rebuild else [2])


@pytest.mark.parametrize("signal", ["cancelled", "deadline", "caller"])
@pytest.mark.parametrize(
    "retain,phase,rebuild",
    [
        (False, "active", True),
        (True, "active", True),
        (True, "discard", True),
        (False, "late_item", True),
        (False, "late_rule", False),
        (False, "refusal", False),
    ],
)
async def test_cancel_preserves_connection_health(tmp_path, retain, phase, signal, rebuild):
    from datetime import timedelta

    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    conn = p.backend.resident.connection
    try:
        req = await selection(ctx)
        deadline = ctx.clock.now() + timedelta(seconds=1)
        req = req.model_copy(
            update={"budget": req.budget.model_copy(update={"deadline": deadline})}
        )
        token = CancelToken()
        job = asyncio.create_task(generate(p, req, token))
        await spin(lambda: "t1" in conn.turns and conn.turns["t1"].started)
        turn = conn.turns["t1"]

        def notify_error():
            srv.notify(
                "t1", "item/completed", turnId=turn.id, item=dict(type="error", message="fixture")
            )

        if phase == "refusal":
            srv.notify("t1", "item/completed", turnId=turn.id, item=dict(type="refusal"))
        elif phase != "late_item":
            notify_error()
        if phase == "active":
            await spin(lambda: any(e.get("item", {}).get("type") == "error" for e in turn.events))
            assert not turn.done.is_set()
        else:
            srv.mode = "no_delete"
            srv.complete("t1", SELECTED.replace("[8]", "[8,9]"))
            await spin(lambda: "t1" in conn.deleting and srv.deleted == ["t1"])
            assert turn.done.is_set() and not job.done()
            if phase in ("late_item", "late_rule"):
                count = len(turn.events)
                if phase == "late_item":
                    notify_error()
                else:
                    srv.notify(
                        "t1", "error", turnId=turn.id, error=dict(message=ERRORS["transient"])
                    )
                await spin(lambda: len(turn.events) > count)
        if signal == "cancelled":
            token.cancel()
        elif signal == "deadline":
            ctx.clock.set(deadline)
        else:
            job.cancel()
        if phase != "active":
            await ctx.clock.drain()
            assert not job.done()
            srv.notify("t1", "thread/deleted")
        await spin(job.done)
        if signal == "caller":
            with pytest.raises(asyncio.CancelledError):
                await job
        else:
            result = await job
            assert result.finish == signal and not result.reply_images
        assert srv.interrupted.is_set() == (phase == "active")
        assert srv.deleted == ["t1"]
        await check_next_selection(ctx, p, conn, rebuild)
    finally:
        await p.stop()


@pytest.mark.parametrize(
    "sequence,expected",
    [
        ("pick8 pick3 complete", 3),
        ("pick8 complete pick3", 8),
        ("pick8 complete pick3 repeat", 8),
        ("pick8 complete repeat", 8),
        ("pick8 complete pick3 refusal", "invalid_response"),
        ("invalid complete pick3 repeat", "invalid_response"),
        ("network invalid complete", "invalid_response"),
        ("network invalid complete trailing", "invalid_response"),
        ("network invalid failed complete", "transient"),
        ("invalid complete network", "invalid_response"),
        ("invalid complete tool", "invalid_response"),
        ("network invalid", "transient"),
        ("network complete", "transient"),
        ("network pick8 complete", "transient"),
        ("invalid complete stderr", "invalid_response"),
        ("pick8 complete stderr", "transient"),
        ("invalid complete exit", "invalid_response"),
        ("pick8 complete exit", "cli_failed"),
        ("invalid complete docker", "invalid_response"),
        ("refusal docker", "invalid_response"),
        ("pick8 complete docker", "unavailable"),
        ("docker", "unavailable"),
        ("invalid docker", "unavailable"),
        # A closed end object, even without LF, can veto a choice but never allow success.
        ("network invalid complete truncated", "invalid_response"),
        ("network invalid partial truncated", "transient"),
        ("network invalid complete trailing truncated", "invalid_response"),
        ("network pick8 complete truncated", "transient"),
        ("pick8 complete truncated", "invalid_response"),
        ("network missing complete", "invalid_response"),
        ("network null complete", "invalid_response"),
        ("network null failed", "transient"),
        ("network broken refusal", "invalid_response"),
        ("network broken invalid complete", "invalid_response"),
        ("network broken pick8 complete", "transient"),
        ("network broken", "transient"),
        ("network broken refusal custom", "transient"),
        ("network invalid complete custom", "transient"),
        ("pick8 complete pick3 repeat custom", 3),
    ],
)
async def test_single_selection_boundary(tmp_path, monkeypatch, sequence, expected):
    from io import BytesIO

    from PIL import Image

    sequence = sequence.split()
    ctx = await context(tmp_path, resident=False)
    module = sys.modules[SPEC.name + ".model"]
    profile = resolved(resident=False)
    if "custom" in sequence:
        profile.pop("preset")
    model = module.Model(ctx, profile, "test", "fictional", "low", asyncio.Semaphore(1))
    model.blocked = None
    model.image = IMAGE
    parts = []
    for color in ("red", "blue"):
        data = BytesIO()
        Image.new("RGB", (4, 4), color).save(data, "PNG")
        ref = await ctx.asset_writer.put(data.getvalue(), "image/png", "fixture")
        parts.append(ImagePart(asset=ref))
    req = chat(
        ctx,
        ChatMessage(role="user", parts=parts),
        reply_image_candidates=[dict(number=8, image_index=1), dict(number=3, image_index=2)],
    )

    def message(n):
        result = dict(type="image_reply", images=[n], text=f"choice {n}")
        return dict(
            type="item.completed",
            item=dict(type="agent_message", text=json.dumps(dict(result=result))),
        )

    events = {
        "missing": dict(type="item.completed", item=dict(type="agent_message")),
        "null": dict(type="item.completed", item=dict(type="agent_message", text=None)),
        "pick8": message(8),
        "pick3": message(3),
        "invalid": message(9),
        "complete": dict(type="turn.completed", usage=dict(input_tokens=3, output_tokens=1)),
        "repeat": dict(type="turn.completed", usage=dict(input_tokens=47, output_tokens=11)),
        "network": dict(type="error", message=ERRORS["transient"]),
        "refusal": dict(type="refusal"),
        "failed": dict(type="turn.failed", error=dict(message=ERRORS["transient"])),
        "tool": dict(type="item.started", item=dict(type="command_execution")),
    }

    async def launch(*args, **kwargs):
        lines = [json.dumps(dict(type="turn.started"))]
        for k in sequence:
            if k in events:
                lines.append(json.dumps(events[k]))
            elif k == "partial":
                lines.append(json.dumps(events["complete"])[:-1])
            elif k == "broken":
                lines.append("{")
        return ProcessResult(
            stdout="\n".join(lines).encode() + (b"\n{" if "trailing" in sequence else b""),
            stderr=ERRORS["transient"].encode() if "stderr" in sequence else b"",
            truncated="truncated" in sequence,
            returncode=125 if "docker" in sequence else int("exit" in sequence),
        ), None

    monkeypatch.setattr(module, "launch", launch)
    result = await model.generate(req, CancelToken())
    if isinstance(expected, int):
        assert result.reply_images == (expected,) and result.text == f"choice {expected}"
        assert (result.usage.input_tokens, result.usage.output_tokens) == (
            (47, 11) if "custom" in sequence else (3, 1)
        )
    else:
        assert result.error and result.error.code == expected
        assert not result.reply_images and not result.tool_calls


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize("signal", ["token", "deadline", "direct", "known", "single"])
async def test_cancel_opening_before_transfer(tmp_path, monkeypatch, retain, signal):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    service = p.backend.resident
    srv = ctx.subprocess.servers[0]
    conn = service.connection
    replies = []
    emit = srv.emit

    def delay_start(**frame):
        if "approvalPolicy" in frame.get("result", {}):
            replies.append(frame)
        else:
            emit(**frame)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(srv, "emit", delay_start)
            for i in range(3):
                req = await selection(ctx)
                token = CancelToken()
                job = asyncio.create_task(generate(p, req, token))
                await spin(lambda: len(replies) == i + 1)
                await ctx.clock.drain()
                if signal == "deadline":
                    ctx.clock.set(req.budget.deadline)
                elif signal == "direct":
                    job.cancel()
                else:
                    token.cancel()
                await ctx.clock.drain()
                assert not job.done()
                key = replies[i]["result"]["thread"]["id"]
                if signal == "known":
                    emit(**replies[i])
                    await spin(lambda: key in conn.threads)
                    assert not conn.sessions.slots and key not in srv.deleted
                if signal != "single":
                    job.cancel()
                    await ctx.clock.drain()
                if signal != "known":
                    emit(**replies[i])
                await spin(job.done)
                if signal == "single":
                    assert (await job).finish == "cancelled"
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await job
                assert service.connection is conn and not conn.dead
                assert not await conn.loaded() and srv.deleted.count(key) == 1
                assert not (conn.threads or conn.pending or conn.deleting or conn.sessions.slots)
                assert not service.active and not srv.turns
        # Both slots are really usable, including the previously cancelled key.
        srv.mode = "hold"
        req = await selection(ctx)
        peer = req.model_copy(
            update={"session": req.session.model_copy(update={"key": "neighbour"})}
        )
        jobs = [asyncio.create_task(generate(p, q)) for q in (req, peer)]
        await spin(lambda: len(srv.turns) == 2)
        assert service.active == 2 and await conn.loaded() == {"t4", "t5"}
        for key in ("t5", "t4"):
            srv.complete(key, SELECTED)
        assert [r.finish for r in await asyncio.gather(*jobs)] == ["stop", "stop"]
        assert await conn.loaded() == ({"t4", "t5"} if retain else set())
    finally:
        await p.stop()


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize("stage", ["opening", "interrupt", "delete"])
async def test_repeated_cancel_preserves_cleanup_bound(tmp_path, monkeypatch, retain, stage):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    service = p.backend.resident
    conn = service.connection
    token = CancelToken()
    emit = srv.emit

    def skip_reply(**frame):
        if "approvalPolicy" not in frame.get("result", {}):
            emit(**frame)

    try:
        if stage == "opening":
            monkeypatch.setattr(srv, "emit", skip_reply)
        else:
            srv.mode = "stuck" if stage == "interrupt" else "hold"
        job = asyncio.create_task(generate(p, await selection(ctx), token))
        await spin(srv.opening.is_set if stage == "opening" else srv.started.is_set)
        await ctx.clock.drain()
        if stage == "delete":
            srv.mode = "no_delete"
        token.cancel()
        await ctx.clock.drain()
        if stage == "delete":
            assert srv.deleted == ["t1"] and "t1" in conn.deleting
        if stage == "interrupt":
            assert srv.interrupted.is_set()
        limit = 5 if stage == "delete" else 10
        await ctx.clock.advance_and_drain(limit - 1)
        for _ in range(2):
            job.cancel()
            await ctx.clock.drain()
        assert not conn.dead and not job.done()
        await ctx.clock.advance_and_drain(1)
        await spin(job.done)
        with pytest.raises(asyncio.CancelledError):
            await job
        await spin(service.ready.is_set)
        assert conn.dead and service.connection is not conn and not service.active
        assert service.reason == ("interrupt_timeout" if stage == "interrupt" else "protocol_error")
        assert not await service.connection.loaded()
    finally:
        await p.stop()


@pytest.mark.parametrize("retain", [False, True])
async def test_cancel_waiting_for_create_writer(tmp_path, retain):
    ctx = await context(tmp_path, sessions=retain)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    service = p.backend.resident
    conn = service.connection
    token = CancelToken()
    try:
        async with conn.writer:
            job = asyncio.create_task(generate(p, await selection(ctx), token))
            await spin(lambda: service.active == 1)
            await ctx.clock.drain()
            assert not conn.pending
            token.cancel()
            await ctx.clock.drain()
        await spin(job.done)
        assert (await job).finish == "cancelled"
        assert not conn.dead and not srv.counter and not conn.pending
    finally:
        await p.stop()


@pytest.mark.parametrize(
    "signal",
    [
        "before",
        "equal",
        "over",
        "early_token",
        "token",
        "caller",
        "after",
        "disconnect",
        "disconnect_token",
        "early_exit",
    ],
)
async def test_return_with_active_neighbour(tmp_path, monkeypatch, signal):
    from datetime import timedelta

    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    service = p.backend.resident
    conn = service.connection
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    req = await selection(ctx)
    other = req.model_copy(
        update={
            "session": req.session.model_copy(update={"key": "neighbour"}),
            "budget": req.budget.model_copy(
                update={"deadline": req.budget.deadline + timedelta(seconds=10)}
            ),
        }
    )
    peer = asyncio.create_task(generate(p, other))
    token = CancelToken()
    points = []
    invoke = p.backend.invoke

    def before_return():
        points.append((job.done(), set(conn.turns)))
        if signal in ("token", "early_token", "disconnect_token"):
            token.cancel()
        if signal == "caller":
            job.cancel()
        offset = {"before": -1, "equal": 0, "over": 1}.get(signal)
        if offset is not None:
            ctx.clock.set(req.budget.deadline + timedelta(microseconds=offset))
        if signal.startswith("disconnect"):
            srv.out.put_nowait(None)
        else:
            srv.complete("t1", SELECTED)

    async def mark_completion(*args, **kwargs):
        answer = await invoke(*args, **kwargs)
        if answer.finish == "stop":
            loop = asyncio.get_running_loop()

            # Signal at completion, or one turn later during the final join.
            def finished(_):
                if signal == "early_token":
                    before_return()
                else:
                    loop.call_soon(before_return)

            asyncio.current_task().add_done_callback(finished)
        return answer

    try:
        await spin(lambda: "t1" in conn.turns and conn.turns["t1"].started)
        with monkeypatch.context() as patch:
            patch.setattr(p.backend, "invoke", mark_completion)
            job = asyncio.create_task(generate(p, req, token))
            await spin(lambda: "t2" in conn.turns and conn.turns["t2"].started)
            srv.complete("t2", SELECTED)
            if signal == "early_exit":
                srv.out.put_nowait(None)
            await spin(job.done)
            if signal == "caller":
                with pytest.raises(asyncio.CancelledError):
                    await job
            else:
                turn = await job
                if signal == "after":
                    token.cancel()
                    ctx.clock.set(req.budget.deadline)
        if signal == "early_exit":
            assert not points and turn.error.code == "unavailable"
        else:
            assert points == [(False, {"t1"})]
            if signal != "caller":
                expected = {
                    "token": "cancelled",
                    "disconnect_token": "cancelled",
                    "early_token": "cancelled",
                    "equal": "deadline",
                    "over": "deadline",
                }.get(signal, "stop")
                assert turn.finish == expected
                assert turn.quota and turn.quota.windows[0].remaining_ratio == 0.79
                assert list(turn.reply_images) == ([8] if expected == "stop" else [])
                assert (
                    turn.usage.input_tokens,
                    turn.usage.output_tokens,
                    turn.usage.cached_input_tokens,
                    turn.usage.cache_write_input_tokens,
                ) == (21, 2, 9, 5)
        result = await peer
        if signal.startswith("disconnect") or signal == "early_exit":
            assert result.error.code == "unavailable" and conn.dead
            await spin(service.ready.is_set)
            assert service.connection is not conn and not await service.connection.loaded()
        else:
            assert result.finish == "stop"
        keep = signal in ("before", "after")
        ctx.subprocess.servers[-1].mode = "select"
        assert (await generate(p, await selection(ctx))).finish == "stop"
        assert (logged(ctx)["session"] == "continued") == keep
        if not conn.dead:
            assert ("t2" in await conn.loaded()) == keep
            assert srv.deleted.count("t2") == int(not keep)
    finally:
        if not peer.done():
            peer.cancel()
        await asyncio.gather(peer, return_exceptions=True)
        await p.stop()


@pytest.mark.parametrize("network", [False, True])
async def test_empty_completion_during_delete_failure(tmp_path, network):
    ctx = await context(tmp_path)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "hold"
    service = p.backend.resident
    try:
        job = asyncio.create_task(generate(p, await selection(ctx)))
        await spin(srv.started.is_set)
        srv.mode = "no_delete"
        if network:
            srv.notify("t1", "error", error=dict(message=ERRORS["transient"]))
        srv.notify(
            "t1", "turn/completed", turn=dict(id=srv.history["t1"][-1]["id"], status="completed")
        )
        await spin(lambda: bool(srv.deleted))
        await ctx.clock.drain()
        await ctx.clock.advance_and_drain(5)
        result = await job
        assert result.error.code == ("unavailable" if network else "invalid_response")
        assert not result.reply_images and service.reason == "protocol_error"
        await spin(service.ready.is_set)
        assert srv.closed and not await service.connection.loaded()
    finally:
        await p.stop()


@pytest.mark.parametrize(
    "early", ["blocked", "error", "auth_invalid", "encoding", "warning", "matched", "tool"]
)
async def test_unconfirmed_items(tmp_path, monkeypatch, early):
    ctx = await context(tmp_path, sessions=True)
    p = await boot(ctx)
    srv = ctx.subprocess.servers[0]
    srv.mode = "select"
    service = p.backend.resident
    conn = service.connection
    try:
        req = await selection(ctx)
        assert list((await generate(p, req)).reply_images) == [8]
        key = srv.turns[0][0]
        stale = srv.history[key][0]["id"]
        assert list((await generate(p, req)).reply_images) == [8]
        assert stale != srv.history[key][-1]["id"]
        write = srv.write

        async def issue(line):
            rpc = json.loads(line)
            if rpc["method"] != "turn/start":
                return await write(line)
            assert rpc["params"]["threadId"] == key
            tid = "current" if early == "matched" else stale
            if early in ("blocked", "matched"):
                srv.notify(
                    key,
                    "item/completed",
                    turnId=tid,
                    item=dict(type="error"),
                    code="content_filter",
                )
            elif early == "tool":
                srv.notify(key, "item/completed", turnId=tid, item=dict(type="commandExecution"))
            elif early == "auth_invalid":
                srv.notify(key, "error", turnId=tid, error=dict(message=ERRORS[early]))
            elif early == "encoding":
                srv.notify(
                    key, "item/completed", turnId=tid, item=dict(type="reasoning", text="\ud800")
                )
            elif early == "warning":
                srv.notify(
                    key, "configWarning", turnId=tid, message=next(iter(codex.STARTUP_WARNINGS))
                )
            else:
                srv.notify(
                    key, "item/completed", turnId=tid, item=dict(type="error", message="fixture")
                )
            if early == "matched":
                srv.notify(key, "turn/started", turn=dict(id=tid))
            srv.emit(
                id=rpc["id"],
                error=dict(message=ERRORS["cli_failed" if early == "error" else "transient"]),
            )

        with monkeypatch.context() as patch:
            patch.setattr(srv, "write", issue)
            turn = await generate(p, req)
        if early == "tool":
            assert turn.error.code == "tool_activity"
            await spin(service.ready.is_set)
            assert conn.dead and srv.closed and service.reason == "tool_activity"
            assert service.connection is not conn and not conn.turns
            return
        assert turn.error.code == {"matched": "invalid_response", "error": "cli_failed"}.get(
            early, "transient"
        )
        assert logged(ctx)["startup_warnings"] == 0
        assert service.connection is conn and not conn.dead
        assert len(srv.turns) == 2 and not conn.turns
        assert (await generate(p, req)).reply_images == (8,)
        assert len(srv.turns) == 3
    finally:
        await p.stop()
