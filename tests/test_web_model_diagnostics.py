"""Structured image replies reach the chat router even if diagnostics fail."""

import asyncio
import json
import runpy
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import pytest

from clytie.plugin_host.support import FileStorage
from clytie.sdk.types import ModelTurn, ProcessResult

from .log_faults import LOG_MODES, inject_log
from .test_agent import event, finish
from .test_web_sharing import choose, photos, read_page, register_web_models, setup
from .test_web_task_registration import committed_batches, evidence

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
API = ("chat_completions", "responses")
CLI = ("single", "resident", "retained")
ACK = "Checking the fictional picture."
NOTICE = "Fictional failure notice."


def http_model(backend, case):
    api = runpy.run_path(str(PLUGINS / "openai-api/tests/test_model.py"))
    if case == "network":
        response = api["response"](status=503, data={"error": {"code": "server_error"}})
    elif case == "safety":
        response = api["response"](status=400, data={"error": {"code": "content_policy_violation"}})
    else:
        calls = [
            dict(name="core_final_image_reply", arguments='{"text":"","images":[1]}'),
            dict(name="echo", arguments='{"text":"fixture"}'),
        ]
        if backend == "responses":
            output = [dict(type="function_call", call_id=str(i), **c) for i, c in enumerate(calls)]
            data = dict(
                status="completed",
                output=output if case == "mixed" else [dict(type="refusal")],
                usage=dict(input_tokens=13, output_tokens=4),
            )
        else:
            tools = [dict(type="function", id=str(i), function=c) for i, c in enumerate(calls)]
            choice = (
                dict(message=dict(tool_calls=tools), finish_reason="tool_calls")
                if case == "mixed"
                else dict(message=dict(refusal="declined"), finish_reason="stop")
            )
            data = dict(choices=[choice], usage=dict(prompt_tokens=13, completion_tokens=4))
        response = api["response"](data=data)
    ctx, model = api["setup"].__wrapped__()(response)
    model.api = backend
    return ctx, model, ctx.http.calls


async def cli_model(stack, tmp_path, monkeypatch, backend, case):
    monkeypatch.setitem(sys.modules, "resident_fixture", None)
    cli = runpy.run_path(str(PLUGINS / "cli-model/tests/test_resident.py"))
    ctx = await cli["context"](tmp_path / "offline", sessions=backend == "retained")
    if backend != "single":
        plugin = await cli["boot"](ctx)
        stack.push_async_callback(plugin.stop)
        server = ctx.subprocess.servers[0]
        if case == "delete":
            server.mode = "refused_item"
            write_line = server.write

            async def reject_delete(line):
                rpc = json.loads(line)
                if rpc["method"] == "thread/delete":
                    server.emit(id=rpc["id"], error=dict(code=-32_000, message="fixture"))
                    return
                await write_line(line)

            monkeypatch.setattr(server, "write", reject_delete)
        elif case == "network_invalid":
            complete = server.complete

            def interrupted(key, *args, **kwargs):
                server.notify(
                    key, "error", willRetry=True, error=dict(message=cli["ERRORS"]["transient"])
                )
                complete(key, '{"result":{"type":"image_reply","images":[1,9],"text":""}}')

            monkeypatch.setattr(server, "complete", interrupted)
        else:
            server.mode = "malformed" if case == "invalid" else "refused_rpc"
        return ctx, plugin.backend, server.turns

    ctx.storage = FileStorage(tmp_path / "test-storage", ctx.clock)
    module = sys.modules[cli["SPEC"].name + ".model"]
    model = module.Model(
        ctx, cli["resolved"](resident=False), "test", "fictional", "low", asyncio.Semaphore(1)
    )
    model.blocked = None
    calls = []

    async def launch(ctx, runner, folder, *args, **kwargs):
        calls.append(folder)
        if case in ("cleanup", "both", "valid_cleanup"):
            (folder / "unexpected").mkdir()
        if case in ("malformed_status", "both"):
            (ctx.storage.path / ".values.json").write_text("{", encoding="utf8")
        event = dict(type="refusal")
        if case in ("invalid", "valid", "valid_cleanup"):
            text = (
                "{"
                if case == "invalid"
                else '{"result":{"type":"image_reply","images":[1],"text":""}}'
            )
            event = dict(type="item.completed", item=dict(type="agent_message", text=text))
        elif case == "transient":
            event = dict(type="error", message="stream disconnected before completion: fixture")
        events = [dict(type="turn.started"), event, dict(type="turn.completed")]
        if case in ("network_invalid", "network_invalid_cut"):
            events[1:2] = [
                dict(type="error", message=cli["ERRORS"]["transient"]),
                dict(
                    type="item.completed",
                    item=dict(
                        type="agent_message",
                        text='{"result":{"type":"image_reply","images":[1,9],"text":""}}',
                    ),
                ),
            ]
        data = "\n".join(map(json.dumps, events)).encode()
        return ProcessResult(
            stdout=data, stderr=b"", returncode=0, truncated=case == "network_invalid_cut"
        ), None

    monkeypatch.setattr(module, "launch", launch)
    return ctx, model, calls


@pytest.mark.parametrize(
    "backend,case,mode",
    [
        *((backend, "refusal", mode) for backend in API + CLI for mode in LOG_MODES),
        *((backend, "network_invalid", "normal") for backend in CLI),
        ("single", "network_invalid_cut", "normal"),
        *((backend, "network", mode) for backend in API for mode in ("normal", "direct_cancel")),
        *((backend, "mixed", "direct_error") for backend in API),
        *((backend, "safety", "handler_cancel") for backend in API),
        *((backend, "invalid", "direct_cancel") for backend in CLI),
        *(
            (backend, "delete", mode)
            for backend in ("resident", "retained")
            for mode in ("normal", "direct_cancel")
        ),
        *(
            (backend, "status", mode)
            for backend in CLI
            for mode in ("normal", "handler_error", "direct_cancel")
        ),
        *(
            ("single", case, mode)
            for case in ("cleanup", "malformed_status", "both")
            for mode in ("normal", "direct_error", "handler_cancel")
        ),
    ],
)
async def test_selection_result_survives_diagnostics(tmp_path, monkeypatch, mode, backend, case):
    first = read_page(3, image_task=True)
    first["text"] = ACK
    a, channel, script = await setup(
        tmp_path,
        monkeypatch,
        first,
        replies=dict(fallback_private=NOTICE),
        model_outage=dict(retry_backoff_seconds=[0] if case.startswith("network_invalid") else []),
    )
    async with AsyncExitStack() as stack:
        stack.push_async_callback(finish, a)
        features = channel.features().model_copy(update={"supports_react": False})
        channel.features = lambda: features
        (other,) = await register_web_models(a, script, tmp_path, 2)
        updates, results, fallbacks = [], [], []
        if backend in CLI:
            ctx, adapter, calls = await cli_model(stack, tmp_path, monkeypatch, backend, case)
            write = ctx.storage.set

            async def store(key, value):
                if key == "last_error:test":
                    updates.append(value)
                    if case == "status":
                        raise OSError("fictional status fault")
                await write(key, value)

            monkeypatch.setattr(ctx.storage, "set", store)
        else:
            ctx, adapter, calls = http_model(backend, case)
        ctx.clock = a.clock
        ctx.assets = a.host.asset_store.bind(a.cid, "picture-model-0")
        ctx.log = a.log
        logs = inject_log(
            monkeypatch,
            a.log,
            mode,
            "cli_model.call",
            "cli_model.status_write_failed",
            "cli_model.cleanup_failed",
            "model_backend_error",
        )
        history = committed_batches(monkeypatch)

        async def primary(req, cancel):
            turn = await adapter.generate(req, cancel)
            results.append(turn.error.code)
            return turn

        async def fallback(req, cancel):
            fallbacks.append(len(req.reply_image_candidates))
            return ModelTurn(usage=dict(input_tokens=17, output_tokens=3), **choose(1))

        script.turns.append(primary)
        if case.startswith("network_invalid"):
            script.turns.append(primary)
        other.generate = fallback
        trace = await a.receive(event(a))
        await a.drain()
        row = a.ledger.get("record", trace)
        intents, attempts, ack = evidence(a.ledger, trace)
        audit = a.ledger.rows("audit")
        usage = [r for r in audit if r["kind"] == "model.usage"]
        network = case == "network"
        assert fallbacks == ([1] if network else [])
        error = (
            "transient"
            if network
            else "invalid_response"
            if backend in CLI or case == "mixed"
            else "incomplete_response"
        )
        assert results == [error]
        assert len(calls) == 1
        assert len(a.ledger.rows("invocation")) == 1
        assert row["notified"] and row["exec_status"] == ("ok" if network else "error")
        assert row["model_calls"] == len(usage) == len(script.requests) == 2
        assert not [r for r in audit if r["kind"] in ("model.retry", "model.late_result")]
        assert not a.model_outage.status()
        last = usage[-1]
        assert (
            last["backend"],
            last["plugin"],
            last["finish"],
            last["image_count"],
            last["timing"],
        ) == (
            "model:2" if network else "model",
            "picture-model-1" if network else "picture-model-0",
            "stop" if network else "error",
            1,
            "on_time",
        )
        assert last["fallback_from"] == (
            [{"backend": "model", "code": "transient"}] if network else []
        )
        tokens = (
            (17, 3) if network else (13, 4) if backend in API and case != "safety" else (None, None)
        )
        assert (last["input_tokens"], last["output_tokens"]) == tokens
        assert len(ack) == 1 and ack[0]["reason"] == "sent"
        assert ack[0]["intent_ids"] == [channel.sent[0].intent_id]
        assert len(photos(channel)) == int(network)
        assert list(history[trace]) == list(intents) == [m.intent_id for m in channel.sent]
        assert len(attempts) == len(intents)
        assert all(
            r["receipt"]["status"] == "sent" and r["receipt"]["intent_id"] == r["intent_id"]
            for r in attempts
        )
        if not network:
            assert row["error"]["code"] == "model_error"
            assert not any(r.get("web_image_sources") for r in history[trace].values())
            assert [r["parts"][0]["text"] for r in intents.values()] == [ACK, NOTICE]
        if backend in CLI:
            if case == "delete":
                assert adapter.resident.reason == "protocol_error"
            cleanup = case in ("cleanup", "both")
            broken = case in ("status", "malformed_status", "both")
            assert updates == ["exchange_cleanup" if cleanup else "invalid_response"]
            if backend == "single":
                assert calls[0].exists() == cleanup
                if cleanup:
                    assert (calls[0] / "unexpected").is_dir()
            if case in ("malformed_status", "both"):
                assert (ctx.storage.path / ".values.json").read_text(encoding="utf8") == "{"
            elif not broken:
                assert await ctx.storage.get("last_error:test") == updates[0]
            (summary,) = [f for name, f in logs if name == "cli_model.call"]
            assert summary["code"] == "invalid_response" and summary["images"] == 1
            assert summary.get("session") == ("new" if backend == "retained" else None)
            assert [f for name, f in logs if name == "cli_model.cleanup_failed"] == [
                dict(profile="test", code="exchange_cleanup")
            ] * cleanup
            assert [f for name, f in logs if name == "cli_model.status_write_failed"] == [
                dict(profile="test")
            ] * broken
        else:
            assert [(tag, fields["error_code"]) for tag, fields in logs] == [
                ("model_backend_error", error)
            ]


@pytest.mark.parametrize("case", ["cancel", "plain", "transient", "valid", "valid_cleanup"])
async def test_cli_status_error_boundaries(tmp_path, monkeypatch, case):
    from clytie.sdk import CancelToken
    from clytie.sdk.testing.samples import sample_request
    from clytie.sdk.types import ChatMessage, ImagePart, ReplyImageCandidate

    async with AsyncExitStack() as stack:
        ctx, adapter, calls = await cli_model(stack, tmp_path, monkeypatch, "single", case)
        asset = await ctx.asset_writer.put(b"fictional", "image/png", "fixture")
        req = sample_request(ctx.clock).model_copy(
            update=dict(
                messages=[ChatMessage(role="user", parts=[ImagePart(asset=asset)])],
                reply_image_candidates=[]
                if case == "plain"
                else [ReplyImageCandidate(number=1, image_index=1)],
            )
        )
        if case in ("plain", "transient", "cancel"):
            failure = asyncio.CancelledError() if case == "cancel" else OSError("fixture")
            attempts = []

            async def fault(key, value):
                attempts.append(value)
                raise failure

            monkeypatch.setattr(ctx.storage, "set", fault)
            with pytest.raises(type(failure)) as raised:
                await adapter.invoke(req, CancelToken())
            assert raised.value is failure
            assert attempts == ["transient" if case == "transient" else "invalid_response"]
        else:
            result = await adapter.generate(req, CancelToken())
            if case == "valid_cleanup":
                assert result.error.code == "exchange_cleanup" and not result.reply_images
                assert calls[0].exists()
            else:
                assert list(result.reply_images) == [1] and not calls[0].exists()
        assert len(calls) == 1 and not adapter.gate.locked()
