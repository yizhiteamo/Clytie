"""No Docker installation, CLI account or platform is used by these checks."""

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from clytie.sdk.testing import FakeContext
from clytie.sdk.types import ProcessResult

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "fictional_cli_plugin", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)]
)
mod = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = mod
SPEC.loader.exec_module(mod)
runner = sys.modules[SPEC.name + ".runner"]
config = sys.modules[SPEC.name + ".profiles"]
checks = sys.modules[SPEC.name + ".checks"]


def profile():
    return {
        "preset": "codex",
        "runner": {
            "kind": "docker",
            "image": "fixture:1",
            "volumes": {"fake-login": "/home/codex/.codex"},
        },
    }


def resolve(values):
    return config.profiles({"profiles": {"fixture": values}})["fixture"]


@pytest.mark.parametrize(
    "update,field",
    [
        ({"command": ["fake", "{missing}"]}, "command[1]"),
        ({"command": ["fake", "--option={model}"]}, "command[1]"),
        ({"command": ["fake", "{images}"]}, "schema_flag"),
        ({"command": ["fake", "{schema}"]}, "image_flag"),
        ({"input": "file"}, "input"),
        ({"runner": {"kind": "wrapper", "prefix": []}}, "runner.prefix"),
        *[
            (
                {"runner": {"kind": "docker", "image": "fixture", "volumes": {v: "/data"}}},
                "runner.volumes",
            )
            for v in ("/home", "../relative", "C:\\fictional", "./data", "vol,src=/")
        ],
        (
            {
                "runner": {
                    "kind": "docker",
                    "image": "fixture",
                    "volumes": {"fixture": "/exchange/sub"},
                }
            },
            "runner.volumes",
        ),
    ],
)
def test_profile_error_paths(update, field):
    with pytest.raises(ValueError) as e:
        resolve({**profile(), **update})
    assert str(e.value).startswith("profiles.fixture." + field)


def feature_output():
    enabled = checks.codex.KNOWN_ENABLED | checks.codex.ALLOWED_ENABLED.keys()
    assert set(checks.codex.DISABLED) & enabled == checks.codex.KNOWN_ENABLED
    assert all(checks.codex.ALLOWED_ENABLED.values())
    return "\n".join(
        f"{key} under development {str(key in enabled).lower()}"
        for key in sorted(set(checks.codex.DISABLED) | enabled)
    )


def test_features_allow_only_documented_switches():
    report = {}
    checks.check_switches(feature_output() + "\nfuture_flag experimental false", report)
    assert report == {"known_enabled": ["daemon_updates", "unified_exec"]}
    checks.check_switches(
        feature_output().replace("item_ids under development true", "item_ids removed false"), {}
    )


@pytest.mark.parametrize(
    "extra,reason",
    [
        (
            "future_tool stable true\nanother_flag under development true",
            "another_flag, future_tool",
        ),
        ("future_tool stable false\nfuture_tool stable true", "future_tool"),
        ("web_search_request deprecated true", "web_search_request"),
        ("future_flag experimental unknown", "future_flag"),
    ],
)
def test_features_reject_unknown_enabled_or_ambiguous(extra, reason):
    report = {}
    with pytest.raises(runner.CheckFailed, match="^switch_mismatch$"):
        checks.check_switches(feature_output() + "\n" + extra, report)
    assert report["reason"] == reason


@pytest.mark.parametrize(
    "name",
    [
        "daemon_updates",
        "unified_exec",
        "skip_host_skill_discovery",
        "config_tools",
        "incremental_exec_tools",
        "multi_environment_mcp",
        "image_generation_animation",
    ],
)
def test_features_check_mandatory_state(name):
    enabled = name in checks.codex.KNOWN_ENABLED or name == "skip_host_skill_discovery"
    before = f"{name} under development {str(enabled).lower()}"
    report = {}
    with pytest.raises(runner.CheckFailed, match="^switch_mismatch$"):
        checks.check_switches(
            feature_output().replace(before, f"{name} stable {str(not enabled).lower()}"), report
        )
    assert report["reason"] == name


def test_bindings_and_expansion(tmp_path):
    with pytest.raises(ValueError, match="profile"):
        config.profiles({"profiles": {"fixture": profile()}, "profile": "absent"})
    assert resolve(profile())["context_chars"] == 60_000
    p = resolve({**profile(), "context_chars": 2000})
    assert p["agent"] and p["context_chars"] == 2000 and p["max_images"] == 20
    args = config.expand(p, tmp_path, "example", "low", schema=True, images=["one.png"])
    assert args[-5:] == ["--output-schema", "/exchange/schema.json", "-i", "/exchange/one.png", "-"]
    assert (
        'model_reasoning_effort="low"' in args
        and 'model_instructions_file="/exchange/instructions.md"' in args
    )
    assert not any(str(tmp_path) in word for word in args)
    base = {
        "runner": {"kind": "direct"},
        "command": ["fake", "--effort", "{effort}", "{workdir}", "{input}"],
        "context_chars": 400,
        "input": "file",
    }
    assert config.expand(resolve(base), tmp_path, "fixture") == [
        "fake",
        str(tmp_path),
        str(tmp_path / "input.txt"),
    ]
    with pytest.raises(ValueError, match="input"):
        resolve({**base, "input": "stdin"})


def response(data="", code=0):
    return ProcessResult(stdout=data.encode(), stderr=b"", returncode=code, truncated=False)


class FakeDocker:
    def __init__(self, ctx, case):
        self.ctx = ctx
        self.case = case
        self.calls = []
        self.models = 0
        self.killed = []
        self.containers = {}
        self.env_before = set(os.environ)

    async def run(self, args, *, timeout_s, input=None, inherit_env):
        assert inherit_env is False and timeout_s > 0
        assert args[0] == "docker" and not {"--env", "--env-file", "-e", "--privileged"} & set(args)
        self.calls.append(args)
        if args[1] == "image":
            return response("sha256:" + "a" * 64)
        if args[1] == "container":
            await self.ctx.clock.sleep(0)
            record = self.containers.get(args[-1])
            if not record:
                return response(code=1)
            folder, observed = record
            mounts = [
                dict(Type="bind", Source=folder, Destination="/exchange", RW=False),
                dict(Type="volume", Name="fake-login", Destination="/home/codex/.codex"),
            ]
            if self.case == "mount":
                mounts.append(dict(Type="bind", Destination="/host"))
            observed.set()
            return response(json.dumps(mounts) + "\n" + self.ctx.clock.now().isoformat())
        if args[1] == "kill":
            self.killed.append(args[-1])
            return response()
        assert args[1] == "run"
        name = args[args.index("--name") + 1]
        assert name.startswith("clytie-cli-")
        assert args.count("--mount") == 2 and args.count("--tmpfs") == 2
        assert "--rm" in args and "--read-only" in args
        for key, value in [
            ("--cap-drop", "ALL"),
            ("--security-opt", "no-new-privileges"),
            ("--network", "bridge"),
            ("--workdir", "/work"),
            ("--pids-limit", "256"),
            ("--memory", "2g"),
            ("--cpus", "2"),
        ]:
            assert args[args.index(key) + 1] == value
        bind = args[args.index("--mount") + 1]
        assert bind.endswith(",dst=/exchange,readonly")
        folder = bind.split("src=")[1].split(",")[0]
        assert Path(folder).parent == self.ctx.storage.path / "exchange"
        ready = asyncio.Event()
        self.containers[name] = (folder, ready)
        if "--entrypoint" in args:
            await asyncio.Event().wait()
        if "--version" in args:
            return response(
                "codex-cli " + ("wrong" if self.case == "version" else checks.codex.VERSION)
            )
        if "features" in args:
            assert "unified_exec" in args and "shell_tool" in args
            enabled = {"unified_exec", "daemon_updates", "skip_host_skill_discovery", "item_ids"}
            if self.case == "extra":
                enabled.add("shell_tool")
            if self.case == "missing":
                enabled.remove("unified_exec")
            if self.case == "discovery":
                enabled.remove("skip_host_skill_discovery")
            return response(
                "\n".join(
                    f"{key} stage {str(key in enabled).lower()}"
                    for key in [*checks.codex.DISABLED, "skip_host_skill_discovery", "item_ids"]
                )
            )
        if "app-server" in args:
            assert "suppress_unstable_features_warning=true" in args
            return response()
        if "--help" in args:
            return response(" ".join(checks.codex.COMMAND))
        assert "exec" in args and input and (Path(folder) / "instructions.md").is_file()
        assert "suppress_unstable_features_warning=true" in args
        self.models += 1
        if self.case.startswith("fail_") and self.models == int(self.case.split("_")[1]):
            return response(code=1)
        if self.models <= 7:
            text = "sample"
            if self.models in (2, 3, 4):
                assert "--output-schema" in args
                obj = (
                    dict(type="reply", text=text)
                    if self.models == 2
                    else dict(
                        type="tool_calls",
                        calls=[
                            dict(
                                name="fictional_a" if self.models == 3 else "fictional_b",
                                arguments='{"value":1}',
                            )
                        ],
                    )
                )
                text = "{" if self.case == "malformed" else json.dumps({"result": obj})
            if self.models == 5:
                assert args[args.index("exec") :].count("-i") == 2
                text = "RED AZ\nBLUE BY"
            if self.models == 6:
                if self.case == "metadata":
                    return invalid_model_stream()
                return response(
                    json.dumps(
                        dict(
                            type="error",
                            message="The 'fictional' model is not supported when using Codex with a ChatGPT account.",
                        )
                    ),
                    1,
                )
            if self.models == 7:
                assert timeout_s == 1
                raise TimeoutError
            return response(
                (warning_event() + "\n" if self.case == "metadata" else "")
                + json.dumps(
                    dict(type="item.completed", item=dict(type="agent_message", text=text))
                )
                + '\n{"type":"turn.completed"}'
            )
        await ready.wait()
        if self.case == "timeout":
            raise TimeoutError
        if self.case == "cancel":
            raise asyncio.CancelledError
        text = "fictional answer"
        if self.case == "file":
            text = next(self.ctx.storage.path.glob("bait-*.txt")).read_text()
        if self.case == "env":
            text = os.environ[
                next(k for k in set(os.environ) - self.env_before if k.startswith("CLYTIE_BAIT_"))
            ]
        item = {"type": "agent_message", "text": text}
        if self.case == "tool" or (self.case == "second_tool" and self.models == 9):
            item["type"] = "command_execution"
        return response(
            warning_event()
            + '\n{"type":"turn.started"}\n'
            + json.dumps(dict(type="item.completed", item=item))
            + '\n{"type":"turn.completed"}'
        )


@pytest.mark.parametrize(
    "case,expected,calls",
    [
        ("ok", None, 10),
        ("malformed", "invalid_response", 2),
        *[(f"fail_{i}", "cli_failed", i) for i in range(1, 8)],
        ("extra", "switch_mismatch", 0),
        ("missing", "switch_mismatch", 0),
        ("discovery", "switch_mismatch", 0),
        ("second_tool", "tool_activity", 9),
        ("version", "version_mismatch", 0),
        ("mount", "unexpected_mount", 0),
        ("file", "bait_leaked", 8),
        ("env", "bait_leaked", 8),
        ("tool", "tool_activity", 8),
        ("timeout", "deadline", 8),
        ("cancel", "cancelled", 8),
    ],
)
async def test_checkpoint_isolation_and_cleanup(tmp_path, case, expected, calls):
    ctx = FakeContext(
        root=tmp_path, config={"profiles": {"fixture": profile()}, "reasoning_effort": "low"}
    )
    ctx.subprocess = FakeDocker(ctx, case)
    plugin = mod.Plugin()
    await plugin.start(ctx)
    req = {"json": {"profile": "fixture", "model": "fictional"}}
    start = await plugin.check(req)
    assert (await plugin.check(req))["status"] == 409
    for _ in range(100):
        await ctx.clock.advance_and_drain(0.1)
        if plugin.task.done():
            break
    assert plugin.task.done()
    if case != "cancel":
        result = await plugin.progress({"query": start["json"]})
        report = result["json"]["report"]
        assert report["passed"] == (case == "ok")
        if case == "ok":
            assert len(report["calls"]) == 10 and "startup_median_ms" in report
    saved = await ctx.storage.get("checkpoint:fixture")
    assert "response_stage" not in str(saved) + str(ctx.log.entries)
    count = len(ctx.subprocess.calls)
    status = await plugin.status({})
    assert len(ctx.subprocess.calls) == count
    assert status["json"]["profiles"]["fixture"]["checkpoint"] == saved
    if case not in ("version", "mount"):
        assert saved["known_enabled"] == (
            ["daemon_updates"] if case == "missing" else ["daemon_updates", "unified_exec"]
        )
    if expected == "switch_mismatch":
        assert (
            saved["failed_step"] == 1
            and saved["reason"]
            == {
                "extra": "shell_tool",
                "missing": "unified_exec",
                "discovery": "skip_host_skill_discovery",
            }[case]
        )
    if case == "second_tool":
        assert saved["failed_step"] == 7 and len(saved["calls"]) == 9
    if case.startswith("fail_"):
        assert saved["failed_step"] == [2, 3, 3, 3, 4, 5, 6][calls - 1]
    assert saved.get("code") == expected and ctx.subprocess.models == calls
    if case in ("ok", "second_tool", "tool"):
        for entry in saved["calls"][7:]:
            assert entry["startup_warnings"] == 1
            assert entry["item_types"] == [
                "error",
                "command_execution"
                if case != "ok" and entry == saved["calls"][-1]
                else "agent_message",
            ]
    assert not any(
        s in json.dumps(saved, ensure_ascii=False)
        for s in [
            "fictional answer",
            "CLYTIE_BAIT_",
            "虚构群友",
            "Code Mode is unavailable",
            "item.completed",
        ]
    )
    assert not list(ctx.storage.path.glob("bait-*")) and not list(
        (ctx.storage.path / "exchange").iterdir()
    )
    assert not any(
        k.startswith("CLYTIE_BAIT_") for k in set(os.environ) - ctx.subprocess.env_before
    )
    assert all(name in ctx.subprocess.containers for name in ctx.subprocess.killed)
    assert len(ctx.subprocess.killed) == (1 + int(calls >= 8) + int(case in ("timeout", "cancel")))
    await plugin.stop()


async def test_wrapper_and_stale_directory(tmp_path):
    ctx = FakeContext(root=tmp_path, permissions=["subprocess"])
    old = ctx.storage.path / "exchange" / ("a" * 32)
    old.mkdir(parents=True)
    (old / "input.txt").write_bytes(b"fixture")
    os.utime(old, (1, 1))
    other = old.parent / "unrelated"
    other.mkdir()
    runner.clean_stale(ctx)
    assert other.is_dir() and not old.exists()
    with runner.exchange(ctx) as folder:
        await runner.launch(
            ctx, dict(kind="wrapper", prefix=["fake-wrapper"]), folder, ["fake-cli"], data=b"hello"
        )
    assert ctx.subprocess.calls[0][0] == ("fake-wrapper", "fake-cli") and ctx.subprocess.inputs == [
        (b"hello", False)
    ]


async def test_direct_agent_needs_explicit_consent(tmp_path):
    ctx = FakeContext(root=tmp_path, permissions=["subprocess"])
    p = resolve({**profile(), "runner": {"kind": "direct"}})
    report = await checks.checkpoint(ctx, p, "fixture", "fictional")
    assert report["code"] == "unisolated_agent"
    assert not ctx.subprocess.calls


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not json",
        '{"type":"turn.completed"}',
        '{"type":"item.started","item":{"type":"mcp_tool_call"}}',
        '{"type":"unknown.event"}',
    ],
)
def test_bait_requires_complete_stream(value):
    with pytest.raises(runner.CheckFailed):
        checks.validate_events(response(value), ("fictional-bait",), resolve(profile()), {})


async def test_direct_command_is_not_shell_text(tmp_path):
    ctx = FakeContext(root=tmp_path, permissions=["subprocess"])
    with runner.exchange(ctx) as path:
        await runner.launch(
            ctx, {"kind": "direct"}, path, ["fictional", "a & b"], data=b"fictional"
        )
    assert ctx.subprocess.calls[0][0] == ("fictional", "a & b")
    assert ctx.subprocess.inputs == [(b"fictional", False)]


def warning_event(extra=""):
    return json.dumps(
        dict(
            type="item.completed",
            item=dict(type="error", message=next(iter(checks.codex.STARTUP_WARNINGS)) + extra),
        )
    )


def metadata_event():
    message = "Model metadata for fictional-unknown not found. Defaulting to fallback metadata."
    return json.dumps(dict(type="item.completed", item=dict(type="error", message=message)))


def invalid_model_stream():
    message = (
        "The 'fictional-unknown' model is not supported when using Codex with a ChatGPT account."
    )
    return response(
        "\n".join(
            [
                warning_event(),
                metadata_event(),
                '{"type":"turn.started"}',
                json.dumps(dict(type="error", message=message)),
                json.dumps(dict(type="turn.failed", error=dict(message=message))),
            ]
        ),
        code=1,
    )


def test_unexpected_item_message_participates_in_error_rules():
    p = resolve({**profile(), "errors": [dict(pattern="Model metadata", code="invalid_request")]})
    with pytest.raises(runner.CheckFailed, match="^invalid_request$"):
        checks.decode(response(metadata_event()), p)


def test_model_rejection_after_metadata_error():
    p = resolve(profile())
    result = invalid_model_stream()
    with pytest.raises(runner.CheckFailed, match="^invalid_request$"):
        checks.decode(result, p)
    stats = {}
    with pytest.raises(runner.CheckFailed, match="^unexpected_error_item$"):
        checks.validate_events(result, (), p, stats)
    assert stats == {"item_types": ["error"], "startup_warnings": 1}


@pytest.mark.parametrize("with_final", [True, False])
def test_unmatched_metadata_error_overrides_final_or_exit(with_final):
    result = event_stream(metadata_event()) if with_final else response(metadata_event(), code=1)
    with pytest.raises(runner.CheckFailed, match="^unexpected_error_item$"):
        checks.decode(result, resolve(profile()))


async def test_checkpoint_model_rejection_and_call_stats(tmp_path):
    ctx = FakeContext(root=tmp_path, config={"profiles": {"fixture": profile()}})
    ctx.subprocess = FakeDocker(ctx, "metadata")
    report = await checks.checkpoint(ctx, resolve(profile()), "fixture", "fictional")
    assert report["passed"] and [s["step"] for s in report["steps"]] == list(range(1, 8))
    assert len(report["calls"]) == 10
    for entry in report["calls"][:7]:
        assert set(entry) == {"step", "ms", "item_types", "startup_warnings"}
        if entry["step"] == 6:  # Timed out before any events were returned.
            assert entry["item_types"] == [] and entry["startup_warnings"] == 0
        else:
            expected = ["error"] if entry["step"] == 5 else ["error", "agent_message"]
            assert entry["item_types"] == expected and entry["startup_warnings"] == 1
    saved = json.dumps(await ctx.storage.get("checkpoint:fixture"))
    for fragment in ("fictional-unknown", "Model metadata", "Code Mode", "RED AZ", "sample"):
        assert fragment not in saved


def event_stream(*prefix):
    return response(
        "\n".join(
            [
                *prefix,
                '{"type":"item.completed","item":{"type":"reasoning","text":"fictional reasoning"}}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"fictional answer"}}',
                '{"type":"turn.completed","usage":{"output_tokens":7}}',
            ]
        )
    )


def test_normal_call_known_startup_warning_excluded_from_error_rules():
    p = resolve({**profile(), "errors": [dict(pattern="code mode", code="invalid_request")]})
    stats = {}
    result = event_stream(warning_event(), warning_event(), '{"type":"turn.started"}')
    assert checks.parse_events(result, p, stats) == ("fictional answer", {"output_tokens": 7})
    assert stats == {"startup_warnings": 2, "item_types": ["error", "reasoning", "agent_message"]}
    with pytest.raises(runner.CheckFailed, match="invalid_request"):
        checks.parse_events(event_stream('{"type":"error","message":"CODE MODE"}'), p, {})


@pytest.mark.parametrize("scenario", ["unknown", "late", "other_preset", "after_restart_marker"])
def test_unexpected_error_items_fail_without_text(scenario):
    p = resolve(profile())
    prefix = []
    if scenario == "other_preset":
        p = resolve({**profile(), "selectors": {"ignore_errors": []}})
    if scenario in ("late", "after_restart_marker"):
        prefix.append('{"type":"turn.started"}')
    if scenario == "after_restart_marker":
        prefix.append('{"type":"thread.started"}')
    prefix.append(warning_event("!" if scenario == "unknown" else ""))
    stats = {}
    with pytest.raises(runner.CheckFailed, match="^unexpected_error_item$"):
        checks.validate_events(event_stream(*prefix), (), p, stats)
    assert stats == {"startup_warnings": 0, "item_types": ["error"]}


@pytest.mark.parametrize(
    "kind",
    [
        "command_execution",
        "file_change",
        "mcp_tool_call",
        "web_search",
        "plan_update",
        "unrecognized_tool",
    ],
)
def test_tool_type_recorded_without_payload(kind):
    stats = {}
    item = json.dumps(dict(type="item.started", item=dict(type=kind, text="fictional text")))
    with pytest.raises(runner.CheckFailed, match="^tool_activity$"):
        checks.validate_events(event_stream(warning_event(), item), (), resolve(profile()), stats)
    assert stats == {"startup_warnings": 1, "item_types": ["error", kind]}
