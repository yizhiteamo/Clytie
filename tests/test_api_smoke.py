"""Windows/Linux real processes use only the repository's fictional fake plugins."""

import shutil
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml

from clytie.api.client import Client, detached_start
from clytie.clock import SystemClock
from clytie.config import load_home
from clytie.supervisor.entry import status

from .daemon_ports import configure_test_api_port
from .process_timeouts import PROCESS_WAIT_TIMEOUT

ROOT = Path(__file__).resolve().parents[1]


async def test_real_detach_api_stop_and_duplicate(tmp_path):
    home = tmp_path / "fictional-home"
    shutil.copytree(ROOT / "examples/home", home)
    port = configure_test_api_port(home)
    clock = SystemClock()
    client = Client(home)
    try:
        started = await detached_start(home, clock)
        assert started["ok"], started
        assert not (await detached_start(home, clock))["ok"]
        for _ in range(250):
            result = await client.request("GET", "/api/v1/status")
            if all(
                v["state"] in {"running", "degraded"}
                for v in result.json["result"]["companions"].values()
            ):
                break
            await clock.sleep(0.1)
        assert result.json["result"]["api_port"] == port
        response = await client.request(
            "POST", "/api/v1/silence", json={"on": True, "confirm": True}
        )
        assert response.status == 200, response.json
        response = await client.request("GET", "/api/v1/companions/companion_a/plugins")
        assert response.status == 200, response.json
        assert any(p["id"] == "fake-model" for p in response.json["result"])
    finally:
        if status(home)["running"]:
            result = await client.request("POST", "/api/v1/supervisor/stop", json={"confirm": True})
            assert result.status == 200, result.json
            for _ in range(PROCESS_WAIT_TIMEOUT * 10):
                if not status(home)["running"]:
                    break
                await clock.sleep(0.1)
        assert not status(home)["running"]


async def test_real_detach_explicit_port_failure_leaves_no_daemon(tmp_path):
    home = tmp_path / "fictional-home"
    shutil.copytree(ROOT / "examples/home", home)
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        path = home / "clytie.local.yaml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        config["api"] = {"port": blocker.getsockname()[1]}
        path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        assert not (await detached_start(home, SystemClock()))["ok"]
    assert not status(home)["running"]


async def wait_running(client, clock):
    for _ in range(200):
        response = await client.request("GET", "/api/v1/status")
        if all(row["state"] == "running" for row in response.json["result"]["companions"].values()):
            return
        await clock.sleep(0.1)
    pytest.fail("companions did not reach running")


@asynccontextmanager
async def running_api(home):
    configure_test_api_port(home)
    client, clock = Client(home), SystemClock()
    try:
        started = await detached_start(home, clock)
        assert started["ok"], started
        await wait_running(client, clock)
        yield client
    finally:
        if status(home)["running"]:
            await client.request("POST", "/api/v1/supervisor/stop", json={"confirm": True})
            for _ in range(PROCESS_WAIT_TIMEOUT * 10):
                if not status(home)["running"]:
                    break
                await clock.sleep(0.1)
        assert not status(home)["running"]


@asynccontextmanager
async def wait_for_home_processes(home, timeout):
    from clytie.api.management_journal import executor_alive
    from clytie.plugin_host.locking import _owner

    from .test_supervisor_smoke import wait_until

    locks = (home / "run/supervisor.lock", home / "companions/companion_a/ledger/.lock")
    identities = []

    def remember(*, required=True):
        for path in locks:
            try:
                with path.open("rb") as stream:
                    owner = _owner(stream.fileno())
            except FileNotFoundError:
                if required:
                    raise
                continue
            identity = {"pid": owner.get("pid"), "started_at": owner.get("started_at")}
            if not identity["pid"] or not identity["started_at"]:
                if required:
                    pytest.fail(f"No process identity published in {path.name}")
                return False
            if identity not in identities:
                identities.append(identity)
            if required:
                assert not owner.get("released") and executor_alive(identity) is True, path
        return True

    try:
        yield remember
    finally:
        # A failed startup or restart may have published a new owner since the last observation.
        await wait_until(
            lambda: (
                not status(home)["running"]
                and remember(required=False)
                and all(executor_alive(identity) is False for identity in identities)
            ),
            SystemClock(),
            timeout,
        )


async def test_first_plugin_enable_is_saved_and_survives_companion_restart(short_tmp_path):
    home = short_tmp_path / "home"
    shutil.copytree(ROOT / "examples/home", home)
    path = home / "companions/companion_a/companion.yaml"
    assert "echo-tool" not in yaml.safe_load(path.read_bytes())["plugins"]
    route = "/api/v1/companions/companion_a"
    async with (
        wait_for_home_processes(home, PROCESS_WAIT_TIMEOUT) as remember,
        running_api(home) as client,
    ):
        remember()
        plan = await client.request(
            "POST", route + "/plugins/plan", json={"op": "enable", "target": "echo-tool"}
        )
        assert plan.status == 200, plan.json
        result = await client.request(
            "POST",
            route + "/plugins/apply",
            json={"plan_id": plan.json["result"]["plan_id"], "confirm": True},
        )
        assert result.status == 200, result.json
        assert yaml.safe_load(path.read_bytes())["plugins"]["echo-tool"] == {
            "enabled": True,
            "approved_permissions": [],
            "config": {},
        }
        assert load_home(home).valid
        restart = await client.request("POST", route + "/restart", json={"confirm": True})
        assert restart.status == 200, restart.json
        await wait_running(client, SystemClock())
        remember()
        plugins = await client.request("GET", route + "/plugins")
        assert plugins.status == 200, plugins.json
        assert any(p["id"] == "echo-tool" and p["enabled"] for p in plugins.json["result"])


@pytest.mark.xdist_group("daemon_races")
async def test_real_two_companion_enable_uninstall_race(tmp_path):
    import asyncio

    from clytie.supervisor.common import read

    home = tmp_path / "fictional-home"
    shutil.copytree(ROOT / "examples/home", home)
    first = home / "companions/companion_a"
    config = yaml.safe_load((first / "companion.yaml").read_bytes())
    assert "echo-tool" not in config["plugins"]
    second = home / "companions/companion_b"
    shutil.copytree(first, second)
    config["id"] = config["names"]["internal"] = "companion_b"
    config["channels"][0]["account"] = "second_bot"
    (second / "companion.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    file = home / "clytie.local.yaml"
    config = yaml.safe_load(file.read_text(encoding="utf-8"))
    config["companions"].append("companion_b")
    config["accounts"]["second_bot"] = {"channel": "fake-channel", "account": "1000000004"}
    file.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    async with running_api(home) as client:

        async def post(cid, op, data):
            return await client.request("POST", f"/api/v1/companions/{cid}/plugins/{op}", json=data)

        # Obtain both plans while both processes have the optional plugin disabled.
        plans = await asyncio.gather(
            post("companion_a", "plan", {"op": "uninstall", "target": "echo-tool"}),
            post("companion_b", "plan", {"op": "enable", "target": "echo-tool"}),
        )
        assert all(p.status == 200 for p in plans), [p.json for p in plans]
        results = await asyncio.gather(
            *[
                post(cid, "apply", {"plan_id": plan.json["result"]["plan_id"], "confirm": True})
                for cid, plan in zip(("companion_a", "companion_b"), plans)
            ]
        )
        assert sum(r.status == 200 for r in results) == 1, [r.json for r in results]
        loser = next(r for r in results if r.status != 200)
        assert loser.json["error"]["code"] in {"plan_stale", "plugin_in_use"}, loser.json
        excluded = read(home / "plugins/.host/uninstalled.json", [])
        plugins = await client.request("GET", "/api/v1/companions/companion_b/plugins")
        active = any(p["id"] == "echo-tool" and p["enabled"] for p in plugins.json["result"])
        assert active == (results[1].status == 200)
        assert ("echo-tool" in excluded) == (results[0].status == 200)
        saved = yaml.safe_load((second / "companion.yaml").read_bytes())["plugins"]
        assert saved.get("echo-tool") == (
            {"enabled": True, "approved_permissions": [], "config": {}} if active else None
        )
        assert load_home(home).valid


async def test_startup_handshake_ignores_early_ack_and_stops_on_eof():
    import asyncio

    from clytie.supervisor.entry import StartupHandshake

    from .test_supervisor import spin

    queue = asyncio.Queue()
    gate = StartupHandshake(asyncio.get_running_loop(), queue)
    gate.observe({"type": "startup_confirmed"})
    assert not gate.confirmed
    gate.observe(None)
    await spin()
    assert gate.cancelled.is_set() and await queue.get() is None
    gate = StartupHandshake(asyncio.get_running_loop(), queue)
    gate.ready.set()
    gate.observe({"type": "startup_confirmed"})
    gate.observe(None)
    await spin()
    assert gate.confirmed and not gate.cancelled.is_set() and queue.empty()


async def test_detach_timeout_closes_launch_pipe(tmp_path, monkeypatch):
    import asyncio
    import io
    from types import SimpleNamespace

    from clytie.sdk.testing import MockClock

    from .test_supervisor import spin

    pipe = io.BytesIO()
    process = SimpleNamespace(pid=42, stdin=pipe, poll=lambda: None)
    monkeypatch.setattr("subprocess.Popen", lambda *_, **__: process)
    clock = MockClock()
    task = asyncio.create_task(detached_start(tmp_path, clock))
    await spin()
    clock.advance(30)
    await spin()
    assert (await task)["error"]["code"] == "startup_timeout"
    assert pipe.closed


def test_launch_scripts_only_start_foreground():
    for name in ("start-clytie.cmd", "start-clytie.sh"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "supervisor start" in text and "--detach" not in text
        assert ".venv" in text
        for forbidden in ("schtasks", "systemctl", "crontab", "mklink", "New-Item", "setx"):
            assert forbidden not in text


@pytest.mark.xdist_group("default_api_ports")
async def test_real_foreground_survives_all_default_ports_occupied(tmp_path):
    import asyncio
    import subprocess

    from clytie.plugin_host.support import timed
    from clytie.supervisor.common import read
    from clytie.supervisor.processes import creation, python_process

    from .test_supervisor_smoke import wait_until

    home = tmp_path / "fictional-home"
    shutil.copytree(ROOT / "examples/home", home)
    blockers = []
    external_ports = set()
    clock = SystemClock()

    async def reachable(port, timeout):
        with socket.socket() as probe:
            probe.setblocking(False)
            try:
                await timed(
                    asyncio.get_running_loop().sock_connect(probe, ("127.0.0.1", port)),
                    clock,
                    timeout,
                )
            except OSError:
                return False
            return True

    async def occupy(port, deadline):
        consecutive = 0
        last_status = "not checked"
        while (remaining := deadline - clock.monotonic()) > 0:
            sock = socket.socket()
            try:
                sock.bind(("127.0.0.1", port))
                sock.listen()
            except OSError:
                sock.close()
            else:
                blockers.append(sock)
                return None

            if await reachable(port, min(1, remaining)):
                consecutive += 1
                if consecutive == 3:
                    external_ports.add(port)
                    return None
                last_status = f"bind failed, TCP connected {consecutive}/3 consecutive times"
            else:
                consecutive = 0
                last_status = "bind failed, TCP connection failed"
            await clock.sleep(min(0.2, max(0, deadline - clock.monotonic())))
        return f"{port}: {last_status}"

    try:
        deadline = clock.monotonic() + PROCESS_WAIT_TIMEOUT
        statuses = await asyncio.gather(*(occupy(port, deadline) for port in range(8765, 8775)))
        unresolved = [status for status in statuses if status is not None]
        assert not unresolved, (
            f"default ports unresolved after {PROCESS_WAIT_TIMEOUT}s: {unresolved}"
        )
        executable, env = python_process()
        env.pop("CLYTIE_HOME", None)
        async with wait_for_home_processes(home, 130) as remember:
            with (tmp_path / "frontend.txt").open("wb") as output:
                front = subprocess.Popen(
                    [executable, "-m", "clytie", "supervisor", "start", "--home", str(home)],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=output,
                    env=env,
                    **creation(),
                )
            try:
                await wait_until(
                    lambda: any(
                        row["state"] == "running"
                        for row in read(home / "run/health.json", {}).get("companions", {}).values()
                    ),
                    clock,
                )
                remember()
                for port in sorted(external_ports):
                    assert await reachable(port, 1), f"外部监听者在测试期间释放了端口 {port}"
                assert front.poll() is None
                assert read(home / "run/health.json")["api_port"] is None
                assert "api_bind_failed" in (tmp_path / "frontend.txt").read_text(encoding="utf-8")
            finally:
                if front.poll() is None:
                    front.kill()
                await asyncio.to_thread(front.wait)
    finally:
        for sock in blockers:
            sock.close()
