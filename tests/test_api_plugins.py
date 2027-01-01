import asyncio
import json
from types import SimpleNamespace

import pytest

from clytie.api.auth import APIError
from clytie.api.cli import execute
from clytie.api.client import Client
from clytie.api.operations import companion_operation
from clytie.api.server import Server
from clytie.config import thaw
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import Audit
from clytie.supervisor.companion import Companion

from .host_helpers import SOURCE, enable, host, plugin
from .test_api_management import management
from .test_supervisor import spin
from .test_supervisor_startup import home_copy


async def test_cli_withdraws_failed_start_and_cold_start_skips_import(
    short_tmp_path, monkeypatch, capsys
):
    cid, pid = "companion_a", "sample-tool"
    home = home_copy(short_tmp_path)
    manifest = plugin(
        home,
        pid,
        """
from pathlib import Path

events = Path(__file__).with_name("events")
def record(event):
    with events.open("a", encoding="utf-8") as stream:
        print(event, file=stream)

record("import")
class Plugin:
    async def start(self, ctx):
        if not events.with_name("ready").exists():
            raise RuntimeError("fixture diagnostic")
    async def stop(self):
        record("stop")
""",
        permissions=["media.inbound.read", "appearance.read"],
        config={"type": "object", "properties": {"level": {"type": "integer"}}},
    )
    events = manifest.with_name("events")
    path = home / "companions" / cid / "companion.yaml"
    original = (
        path.read_text(encoding="utf-8")
        .replace(
            "plugins:\n",
            "plugins:\n  sample-tool:\n    enabled: true # keep\n    priority: 7\n"
            "    approved_permissions: [media.inbound.read]\n    config: {level: 4}\n",
        )
        .encode()
    )
    path.write_bytes(original)
    api = management(home)
    api.svc.companions = [cid]
    api.svc.notifications = SimpleNamespace(undelivered=0)
    server = Server(home, api.clock, api, Audit(home, api.clock), {"port": 0})
    client = Client(home)
    monkeypatch.setattr("clytie.api.client.status", lambda root: {"running": root == home})
    runtime = Companion(home, cid, api.clock)

    async def request(companion_id, op, args, **kwargs):
        assert companion_id == cid
        return await companion_operation(runtime, op, args)

    async def row(**query):
        response = await client.request("GET", f"/api/v1/companions/{cid}/plugins", query=query)
        assert response.status == 200, response.json
        return next(item for item in response.json["result"] if item["id"] == pid)

    api.svc.request = request
    await server.start()
    try:
        stopped = await row(detail="1")
        assert stopped["enabled"] is True and stopped["reason"] is None and not events.exists()
        assert await runtime.start()
        api.svc.rows[cid]["state"] = "running"
        for live in (await row(), await row(detail="1")):
            assert live["enabled"] is False and live["reason"] == "start_failed"
            assert "fixture diagnostic" not in str(live)
        assert runtime.health()["warnings"].count("start_failed") == 1
        assert events.read_text().splitlines() == ["import", "stop"]

        # A later approval on disk awaits restart and must not be granted or lost.
        original = original.replace(
            b"[media.inbound.read]", b"[media.inbound.read, appearance.read]"
        )
        path.write_bytes(original)
        failed = runtime.host.runtimes[cid, pid]
        assert failed.granted_permissions == {"media.inbound.read"}
        args = SimpleNamespace(command="plugin", action="disable", cid=cid, pid=pid)
        replies = iter(["n", "y"])
        monkeypatch.setattr("builtins.input", lambda _: next(replies))
        denied = await execute(args, client)
        assert denied.status == 428 and pid in denied.json["result"]["description"]
        assert path.read_bytes() == original and runtime.agent.config["plugins"][pid]["enabled"]
        patch = {"plugins": {pid: {"enabled": False}}}
        preview = json.loads(capsys.readouterr().out.splitlines()[0])
        assert preview["steps"] == [pid] and preview["config_patch"] == patch
        assert not preview["permission_requests"]
        result = await execute(args, client)
        assert result.status == 200, result.json
        assert thaw(result.json["result"]) == {
            "enabled": [],
            "stopped": [],
            "failed": [],
            "patch": patch,
        }
        assert not runtime.agent.config["plugins"][pid]["enabled"]
        assert not runtime.host.settings[cid]["plugins"][pid]["enabled"]
        assert failed.granted_permissions == {"media.inbound.read"}
        assert "start_failed" not in runtime.health()["warnings"]
        assert (await row())["reason"] is None
        saved = original.replace(b"true # keep", b"false # keep")
        assert path.read_bytes() == saved
        history = path.parent / "config-history"
        assert [p.read_bytes() for p in history.glob("companion.yaml.*")] == [original]
    finally:
        await server.close()
        await runtime.stop()

    manifest.with_name("ready").touch()
    cold = Companion(home, cid, MockClock())
    try:
        assert await cold.start()
        assert events.read_text().splitlines() == ["import", "stop"]
        assert not cold.host.is_active(cid, pid)
        repeat = cold.host.plan_disable(cid, pid)
        assert repeat.steps == () and repeat.config_patch == {"plugins": {}}
        assert (await cold.host.apply(repeat.plan_id))["patch"] == {"plugins": {}}
        await enable(cold.host, pid)
        result = await cold.host.apply(cold.host.plan_disable(cid, pid).plan_id)
        assert result["stopped"] == [pid] and result["patch"] == patch
        assert events.read_text().splitlines() == ["import", "stop", "import", "stop"]
    finally:
        await cold.stop()


async def test_real_plugin_route_mount_panel_and_unavailable(tmp_path):
    source = (
        SOURCE
        + """
    async def route(self, request):
        return {"status": 201, "json": {"method":request["method"], "value":"harmless"}}
"""
    )
    plugin(
        tmp_path,
        "api-example",
        source,
        contributes={
            "api_routes": [
                {
                    "method": "POST",
                    "path": "/plugins/api-example/update",
                    "handler": "route",
                    "audit": True,
                },
                {
                    "method": "GET",
                    "path": "/plugins/api-example/read",
                    "handler": "route",
                    "audit": False,
                },
            ],
            "webui_panels": [
                {
                    "id": "summary",
                    "kind": "kv",
                    "title": "Example",
                    "data_route": "/plugins/api-example/read",
                }
            ],
        },
    )
    h = host(tmp_path)
    try:
        await enable(h, "api-example")
        runtime = SimpleNamespace(home=tmp_path, clock=h.clock, cid="companion_a", host=h)
        args = {
            "pid": "api-example",
            "subpath": "update",
            "method": "POST",
            "query": {},
            "json": {},
        }
        assert await companion_operation(runtime, "plugin_route", args) == {
            "status": 201,
            "json": {"method": "POST", "value": "harmless"},
        }
        assert (await companion_operation(runtime, "panels", {}))[0]["id"] == "summary"
        from aiohttp import ClientSession

        api = management(tmp_path)
        api.svc.rows["companion_a"]["state"] = "running"

        async def transfer(cid, operation, arguments):
            return await companion_operation(runtime, operation, arguments)

        api.transfer = transfer
        server = Server(tmp_path, h.clock, api, Audit(tmp_path, h.clock), {"port": 0})
        await server.start()
        try:
            async with ClientSession() as client:
                headers = {}
                headers["Authorization"] = "Bearer " + server.auth.token
                url = f"http://127.0.0.1:{server.port}/api/v1/companions/companion_a/plugins/api-example/update"
                async with client.post(url, headers=headers, json={}) as response:
                    assert response.status == 201
                    assert (await response.json())["result"]["value"] == "harmless"
                assert '"result":"ok"' in server.audit.path.read_text(encoding="utf-8")
        finally:
            await server.close()
        await h.apply(h.plan_disable("companion_a", "api-example").plan_id)
        with pytest.raises(APIError, match="plugin_unavailable"):
            await companion_operation(runtime, "plugin_route", args)
    finally:
        await h.close()


@pytest.mark.parametrize(
    "value",
    [
        {"status": True, "json": {}},
        {"status": 204, "json": {}},
        {"status": 401, "json": {}},
        {"status": 200, "json": float("nan")},
        {"status": 200, "json": object()},
        {"status": 200, "json": "x" * (1024 * 1024 + 1)},
    ],
)
async def test_plugin_response_invalid_or_oversized(tmp_path, value):
    async def route(request):
        return value

    reg = SimpleNamespace(
        plugin_id="api-example",
        declaration={"path": "/plugins/api-example/read", "method": "GET"},
        implementation=route,
    )
    h = SimpleNamespace(registrations=lambda *_: [reg])
    runtime = SimpleNamespace(home=tmp_path, clock=MockClock(), cid="companion_a", host=h)
    with pytest.raises(APIError) as exc:
        await companion_operation(
            runtime,
            "plugin_route",
            {"pid": "api-example", "subpath": "read", "method": "GET", "query": {}, "json": {}},
        )
    assert exc.value.code in {"plugin_invalid_response", "plugin_response_too_large"}


async def test_plugin_timeout_uses_clock(tmp_path):
    clock = MockClock()

    async def route(request):
        await clock.sleep(100)

    reg = SimpleNamespace(
        plugin_id="api-example",
        declaration={"path": "/plugins/api-example/read", "method": "GET"},
        implementation=route,
    )
    runtime = SimpleNamespace(
        home=tmp_path,
        clock=clock,
        cid="companion_a",
        host=SimpleNamespace(registrations=lambda *_: [reg]),
    )
    task = asyncio.create_task(
        companion_operation(
            runtime,
            "plugin_route",
            {"pid": "api-example", "subpath": "read", "method": "GET", "query": {}, "json": {}},
        )
    )
    await spin()
    clock.advance(10)
    await spin()
    with pytest.raises(APIError, match="plugin_timeout"):
        await task


# Spawned interpreters exercise the same instance exclusion table and OS locks.
def _uninstall_worker(home, cid, target, ready, go, result):
    import asyncio
    from pathlib import Path

    from clytie.clock import SystemClock
    from clytie.plugin_host import PluginHost
    from clytie.plugin_host.host import PlanStale

    from .host_helpers import ROOT

    async def run():
        h = PluginHost(ROOT, Path(home), clock=SystemClock())
        h.configure(cid)
        plan = h.plan_uninstall(cid, target)
        ready.set()
        await asyncio.to_thread(go.wait, 10)
        try:
            for _ in range(3):
                try:
                    await h.apply(plan.plan_id)
                    result.put("ok")
                    return
                except PlanStale:
                    h.refresh()
                    plan = h.plan_uninstall(cid, target)
            result.put("stale")
        finally:
            await h.close()

    asyncio.run(run())


def test_cross_process_exclusion_updates_do_not_lose_writes(tmp_path, monkeypatch):
    import multiprocessing
    from pathlib import Path

    from clytie.supervisor.common import read

    # spawn imports the target by module name, outside pytest's importlib loader.
    # Give that fresh interpreter the explicit location of this fictional fixture.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))

    plugin(tmp_path, "optional-a")
    plugin(tmp_path, "optional-b")
    ctx = multiprocessing.get_context("spawn")
    go = ctx.Event()
    results = ctx.Queue()
    ready = [ctx.Event(), ctx.Event()]
    children = [
        ctx.Process(
            target=_uninstall_worker,
            args=(str(tmp_path), f"companion_{i}", pid, ready[i], go, results),
        )
        for i, pid in enumerate(("optional-a", "optional-b"))
    ]
    try:
        for child in children:
            child.start()
        assert all(event.wait(15) for event in ready)
        go.set()
        for child in children:
            child.join(20)
            assert child.exitcode == 0
        assert [results.get(timeout=2) for _ in children] == ["ok", "ok"]
        assert read(tmp_path / "plugins/.host/uninstalled.json") == ["optional-a", "optional-b"]
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)
        results.close()
