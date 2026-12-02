import asyncio
from types import SimpleNamespace

import pytest
import yaml

from clytie.backup.coordination import transaction
from clytie.backup.restore import validate_contents
from clytie.backup.runtime_capture import capture_online
from clytie.backup.source import capture_instance
from clytie.clock import SystemClock
from clytie.config import load_home
from clytie.kernel.migration import LedgerRuntime
from clytie.plugin_host import PluginHost

from .host_helpers import enable, plugin
from .test_backup_source import ROOT, fictional

SOURCE = """
from clytie.sdk import BackupTicket, BackupView
class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        self.phases = []
    async def stop(self):
        pass
    def backup(self):
        return self
    async def prepare(self, request, cancel):
        self.phases.append('prepare')
        return BackupTicket('fictional-state')
    async def capture(self, ticket, epoch, cancel):
        self.phases.append('capture')
        return BackupView(epoch, 1, 'revision_a', ticket.handle)
    async def materialize(self, view, sink, cancel):
        self.phases.append('materialize')
        async def chunks():
            yield b'fictional-state'
        await sink.write('state.bin', chunks())
    async def release(self, ticket):
        self.phases.append('release')
"""


@pytest.fixture
async def online(short_tmp_path, request):
    home, _ = fictional(short_tmp_path)
    plugin(
        home,
        "snapshot-test",
        source=SOURCE,
        backup={"mode": "snapshot"},
        contributes={"backup": {"snapshot": {"factory": "backup"}}},
    )
    config = home / "companions/companion_a/companion.yaml"
    document = yaml.safe_load(config.read_bytes())
    document["plugins"]["snapshot-test"] = {"enabled": True, "config": {}}
    config.write_text(yaml.safe_dump(document), encoding="utf-8")
    clock = SystemClock()
    report = load_home(home, repo_root=ROOT)
    assert report.valid, report.errors
    host = PluginHost(ROOT, home, clock=clock)
    host.configure_report(report)
    runtime = LedgerRuntime(home, "companion_a", clock)
    owned = getattr(request, "param", False)
    runtime.owner_managed = owned
    await runtime.open()
    storage_owner = None
    if owned:
        from clytie.backup.coordination import companion_coordinator
        from clytie.storage.owner import StorageOwner
        from clytie.storage.runtime import CompanionResources, bind_handles

        storage_owner = await StorageOwner.start(
            lambda: CompanionResources(host, runtime, {}),
            companion_id="companion_a",
            clock=clock,
            coordination_path=companion_coordinator(home, "companion_a", clock).path,
        )
        await runtime.attach_owned(bind_handles(storage_owner, host, runtime))
    else:
        host.memory_store("companion_a", {}, {})
    holder = await enable(host, "snapshot-test")
    owner = SimpleNamespace(
        home=home,
        cid="companion_a",
        clock=clock,
        host=host,
        runtime=runtime,
        report=report,
        management_requests=set(),
        storage_owner=storage_owner,
    )
    try:
        yield owner, holder
    finally:
        try:
            await host.close()
        finally:
            try:
                if storage_owner is not None:
                    await storage_owner.close()
            finally:
                runtime.close()


def record_direct_capture(request, result, phases, started):
    evidence = {
        "phase": "直接捕获，无操作日志",
        "provider_phases": phases,
        "state": result["manifest"]["completeness"],
        "missing": [row["reason"] for row in result["missing"]],
        "waited_seconds": round(asyncio.get_running_loop().time() - started, 3),
        "child_alive": "不涉及",
    }
    request.node.add_report_section("call", "direct capture", repr(evidence))


async def test_online_full_provider_uses_live_object_and_fixed_db_view(online, tmp_path, request):
    owner, holder = online
    store = owner.host.memory_resources[owner.cid][0]
    order = []
    original_prepare = holder.plugin.prepare
    original_capture = holder.plugin.capture
    original_materialize = holder.plugin.materialize
    capturing, write_attempted, responded = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def prepare(*args):
        with store.transaction():
            store.set_meta("prepared_outside_gate", True)
        return await original_prepare(*args)

    async def capture(*args):
        capturing.set()
        await responded.wait()
        return await original_capture(*args)

    async def materialize(*args):
        with store.transaction():
            store.set_meta("materialized_outside_gate", True)
        return await original_materialize(*args)

    holder.plugin.prepare = prepare
    holder.plugin.capture = capture
    holder.plugin.materialize = materialize

    async def callback(cid, work, epoch):
        assert cid == owner.cid
        return await capture_online(owner, work, epoch)

    async def write():
        await capturing.wait()
        # No yield between this signal and entering the real transaction.
        write_attempted.set()
        async with transaction(store):
            store.set_meta("fictional_write", True)
        order.append("written")

    async def response():
        await write_attempted.wait()
        order.append("response")
        responded.set()

    writer = asyncio.create_task(write())
    responder = asyncio.create_task(response())
    try:
        started = asyncio.get_running_loop().time()
        result = await capture_instance(
            owner.home,
            owner.clock,
            tmp_path / "stage",
            source_instance_id="fictional",
            online_ids={owner.cid},
            online=callback,
            epoch="epoch_a",
        )
        record_direct_capture(request, result, holder.plugin.phases, started)
        assert result["manifest"]["completeness"] == "complete", result["missing"]
        await asyncio.gather(writer, responder)
    finally:
        writer.cancel()
        responder.cancel()
        await asyncio.gather(writer, responder, return_exceptions=True)
    assert order == ["response", "written"]
    assert holder.plugin.phases == ["prepare", "capture", "materialize", "release"]
    assert not owner.management_requests
    assert not owner.backup_provider_sessions
    assert (
        tmp_path / "stage/companions/companion_a/plugin-data/snapshot-test/state.bin"
    ).read_bytes() == b"fictional-state"
    validate_contents(tmp_path / "stage", result, repo_root=ROOT)
    import sqlite3

    with sqlite3.connect(tmp_path / "stage/companions/companion_a/memory/memory.sqlite3") as db:
        assert db.execute("SELECT value FROM metadata WHERE key='prepared_outside_gate'").fetchone()
        assert not db.execute("SELECT value FROM metadata WHERE key='fictional_write'").fetchone()
        assert not db.execute(
            "SELECT value FROM metadata WHERE key='materialized_outside_gate'"
        ).fetchone()


async def test_online_home_alias_keeps_instance_plugin_in_package(online, tmp_path, request):
    owner, holder = online
    canonical = owner.home.resolve()
    (canonical / "alias_segment").mkdir()
    owner.home = canonical / "alias_segment" / ".."

    async def callback(cid, work, epoch):
        return await capture_online(owner, work, epoch)

    stage = tmp_path / "alias-stage"
    started = asyncio.get_running_loop().time()
    result = await capture_instance(
        canonical,
        owner.clock,
        stage,
        source_instance_id="fictional",
        online_ids={owner.cid},
        online=callback,
        epoch="alias_epoch",
    )
    record_direct_capture(request, result, holder.plugin.phases, started)
    assert result["manifest"]["completeness"] == "complete", result["missing"]
    local = next(p for p in result["manifest"]["plugins"] if p["id"] == "snapshot-test")
    assert local["manifest_path"] == "plugins/snapshot-test/plugin.json"
    assert (stage / local["manifest_path"]).is_file()
    validate_contents(stage, result, repo_root=ROOT)


async def test_online_provider_failure_is_partial_without_stopping_plugin(online, tmp_path):
    owner, holder = online

    async def broken(ticket, epoch, cancel):
        raise ValueError("fictional failure")

    holder.plugin.capture = broken
    work = tmp_path / "work"
    work.mkdir()
    result = await capture_online(owner, work, "epoch_a")
    assert any(item["component"].endswith(":snapshot-test") for item in result["missing"])
    assert holder.status == "active"
    assert holder.plugin.phases == ["prepare", "release"]
    assert (work / "companions/companion_a/memory/memory.sqlite3").is_file()


async def test_online_capture_budget_failure_does_not_fall_back(online, tmp_path):
    owner, holder = online

    async def slow(ticket, epoch, cancel):
        await owner.clock.sleep(0.4)

    holder.plugin.capture = slow

    async def callback(cid, work, epoch):
        return await capture_online(owner, work, epoch)

    result = await capture_instance(
        owner.home,
        owner.clock,
        tmp_path / "stage",
        source_instance_id="fictional",
        online_ids={owner.cid},
        online=callback,
        epoch="epoch_a",
    )
    assert result["manifest"]["completeness"] == "partial"
    assert result["missing"] == [{"component": "companion:companion_a", "reason": "capture_busy"}]
    assert not (tmp_path / "stage/companions/companion_a/memory/memory.sqlite3").exists()
    assert holder.status == "active"
    assert holder.plugin.phases == ["prepare", "release"]


async def test_online_memory_scope_excludes_providers_and_progress(online, tmp_path):
    import sqlite3

    owner, holder = online

    async def callback(cid, work, epoch):
        return await capture_online(owner, work, epoch, scope="memory")

    result = await capture_instance(
        owner.home,
        owner.clock,
        tmp_path / "stage",
        source_instance_id="fictional",
        scope="memory",
        cid=owner.cid,
        online_ids={owner.cid},
        online=callback,
        epoch="epoch_a",
    )
    assert result["manifest"]["completeness"] == "complete", result["missing"]
    assert len(result["files"]) == 1
    assert holder.plugin.phases == []
    with sqlite3.connect(tmp_path / "stage/companions/companion_a/memory/memory.sqlite3") as db:
        assert not db.execute("SELECT 1 FROM recollect_progress").fetchone()
