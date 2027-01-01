import json
import shutil
from types import SimpleNamespace

import pytest
import yaml

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.cli import main
from clytie.config import load_home, thaw
from clytie.config.permissions import CONSENT_DESCRIPTIONS

from .host_helpers import SOURCE, host, plugin
from .test_api_management import management
from .test_config import make_home, write_yaml

CID, PID = "companion_a", "fixture-reader"
ROUTE = "/companions/<cid>/plugins"
APPEARANCE, INBOUND = "appearance.read", "media.inbound.read"


def managed_host(home, manager, cid=CID):
    h = host(home)
    settings = load_home(home).plugin_configs[cid]["config"]["plugins"]
    h.configure(cid, plugins=thaw(settings))
    runtime = SimpleNamespace(home=home, clock=h.clock, cid=cid, host=h, agent=None)

    async def transfer(companion_id, op, args):
        assert companion_id == cid
        return await companion_operation(runtime, op, args)

    manager.transfer = transfer
    return h


async def plan(manager, op):
    return await manager.plugin_call(ROUTE + "/plan", CID, {"op": op, "target": PID})


async def apply(manager, operation_plan):
    return await manager.plugin_call(ROUTE + "/apply", CID, {"plan_id": operation_plan["plan_id"]})


@pytest.mark.parametrize("record", [None, [INBOUND, INBOUND], ["message.react"]])
def test_companion_schema_rejects_invalid_approval_record(tmp_path, record):
    home, _, _, companion = make_home(tmp_path)
    companion["plugins"][PID] = {"enabled": False, "config": {}, "approved_permissions": record}
    write_yaml(home / "companions" / CID / "companion.yaml", companion)
    report = load_home(home)
    assert any(
        error.pointer.startswith(f"/plugins/{PID}/approved_permissions") for error in report.errors
    )


@pytest.mark.parametrize("prior", [None, [INBOUND]], ids=["missing_record", "existing_record"])
async def test_upgrade_requires_explicit_appearance_approval(tmp_path, capsys, prior):
    home, _, _, companion = make_home(tmp_path)
    manifest_path = plugin(home, PID, permissions=["message.react", INBOUND])
    path = home / "companions" / CID / "companion.yaml"
    companion["plugins"][PID] = {"enabled": True, "config": {}}
    if prior is not None:
        companion["plugins"][PID]["approved_permissions"] = prior
    write_yaml(path, companion)
    manager = management(home)
    manager.svc.companions = [CID]
    h = managed_host(home, manager)
    await h.apply(h.plan_start(CID, PID).plan_id)
    assert h.runtimes[CID, PID].granted_permissions == {"message.react", *(prior or [])}
    await h.close()

    manifest = json.loads(manifest_path.read_bytes())
    manifest.update(version="1.1.0", permissions=[APPEARANCE, INBOUND, "message.react"])
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    h = managed_host(home, manager)
    try:
        await h.apply(h.plan_start(CID, PID).plan_id)
        runtime = h.runtimes[CID, PID]
        assert runtime.granted_permissions == {"message.react", *(prior or [])}
        assert not hasattr(runtime.ctx, "appearance")
        message = f"插件 {PID} 申请 {APPEARANCE}，需要确认"
        assert any(fields.get("message") == message for _, _, fields in h.log.entries)
        assert main(["status", "--home", str(home)]) == 0
        assert message in capsys.readouterr().out
        pending = await plan(manager, "approve")
        assert pending["permission_requests"] == {
            PID: {p: CONSENT_DESCRIPTIONS[p] for p in {APPEARANCE, INBOUND} - set(prior or [])}
        }
        confirm, password, detail = await manager.policy(
            ROUTE + "/apply", {"cid": CID}, {"plan_id": pending["plan_id"]}
        )
        assert confirm and password and CONSENT_DESCRIPTIONS[APPEARANCE] in detail
        assert (
            yaml.safe_load(path.read_bytes())["plugins"][PID].get("approved_permissions") == prior
        )
        assert (await apply(manager, pending))["restart_required"]
        assert yaml.safe_load(path.read_bytes())["plugins"][PID]["approved_permissions"] == [
            APPEARANCE,
            INBOUND,
        ]
        assert runtime.granted_permissions == {"message.react", *(prior or [])}
        assert not (await plan(manager, "approve"))["permission_requests"]
        assert main(["status", "--home", str(home)]) == 0
        assert message not in capsys.readouterr().out
    finally:
        await h.close()
    restarted = managed_host(home, manager)
    try:
        await restarted.apply(restarted.plan_start(CID, PID).plan_id)
        assert restarted.runtimes[CID, PID].granted_permissions == {
            APPEARANCE,
            INBOUND,
            "message.react",
        }
    finally:
        await restarted.close()


async def test_enable_disable_uninstall_and_stopped_companion_reinstall(tmp_path):
    home, _, instance, companion = make_home(tmp_path)
    plugin(home, PID, permissions=[APPEARANCE, INBOUND])
    other = "companion_b"
    path = home / "companions" / CID / "companion.yaml"
    second = home / "companions" / other
    shutil.copytree(path.parent, second)
    companion["id"] = companion["names"]["internal"] = other
    companion["channels"][0]["account"] = "second_bot"
    companion["plugins"][PID] = {
        "enabled": True,
        "config": {},
        "approved_permissions": [APPEARANCE],
    }
    other_path = second / "companion.yaml"
    write_yaml(other_path, companion)
    original = other_path.read_bytes()
    instance["companions"].append(other)
    instance["accounts"]["second_bot"] = {"channel": "fake-channel", "account": "1000000004"}
    write_yaml(home / "clytie.local.yaml", instance)
    api = management(home)
    h = managed_host(home, api)
    try:
        requested = await plan(api, "enable")
        requested_images = {p: CONSENT_DESCRIPTIONS[p] for p in (APPEARANCE, INBOUND)}
        assert requested["permission_requests"] == {PID: requested_images}
        confirm, _, detail = await api.policy(
            ROUTE + "/apply", {"cid": CID}, {"plan_id": requested["plan_id"]}
        )
        assert confirm and all(text in detail for text in requested_images.values())
        await apply(api, requested)
        assert yaml.safe_load(path.read_bytes())["plugins"][PID]["approved_permissions"] == [
            APPEARANCE,
            INBOUND,
        ]
        assert h.runtimes[CID, PID].granted_permissions == {APPEARANCE, INBOUND}
        await apply(api, await plan(api, "disable"))
        assert yaml.safe_load(path.read_bytes())["plugins"][PID]["approved_permissions"] == [
            APPEARANCE,
            INBOUND,
        ]
        uninstall = await plan(api, "uninstall")
        retained = "它们已确认的权限会保留，重新安装后继续有效"
        assert uninstall["stopped_companions"] == [other]
        assert retained in uninstall["stopped_companions_notice"]
        _, _, detail = await api.policy(
            ROUTE + "/apply", {"cid": CID}, {"plan_id": uninstall["plan_id"]}
        )
        assert other in detail and retained in detail
        await apply(api, uninstall)
        assert yaml.safe_load(path.read_bytes())["plugins"][PID] == {"enabled": False, "config": {}}
        assert other_path.read_bytes() == original
        h.restore_available(PID)
        assert (await plan(api, "enable"))["permission_requests"] == {PID: requested_images}
    finally:
        await h.close()
    restarted = managed_host(home, api, other)
    try:
        await restarted.apply(restarted.plan_start(other, PID).plan_id)
        assert restarted.runtimes[other, PID].granted_permissions == {APPEARANCE}
        assert other_path.read_bytes() == original
    finally:
        await restarted.close()


async def test_empty_record_denies_appearance_and_ordinary_enable_prevents_future_implicit_grant(
    tmp_path,
):
    plugin(tmp_path, PID, permissions=["message.react"])
    h = host(tmp_path)
    try:
        change = (await h.apply(h.plan_enable(CID, PID).plan_id))["patch"]["plugins"][PID]
        assert change == {"enabled": True, "approved_permissions": []}
    finally:
        await h.close()
    plugin(tmp_path, PID, permissions=["message.react", APPEARANCE])
    h = host(tmp_path)
    h.configure(CID, plugins={PID: change})
    try:
        await h.apply(h.plan_start(CID, PID).plan_id)
        runtime = h.runtimes[CID, PID]
        assert runtime.granted_permissions == {"message.react"}
        assert not hasattr(runtime.ctx, "appearance")
    finally:
        await h.close()


async def test_pending_restart_approval_survives_disable_and_concurrent_config_change(tmp_path):
    home, _, _, companion = make_home(tmp_path)
    plugin(home, PID, permissions=[APPEARANCE, INBOUND])
    path = home / "companions" / CID / "companion.yaml"
    companion["plugins"][PID] = {"enabled": True, "config": {}}
    write_yaml(path, companion)
    manager = management(home)
    manager.svc.companions = [CID]
    h = managed_host(home, manager)
    try:
        await h.apply(h.plan_start(CID, PID).plan_id)
        pending = await plan(manager, "approve")
        transfer = manager.transfer

        async def edit_during_apply(*args):
            result = await transfer(*args)
            path.write_bytes(path.read_bytes() + b"# concurrent configuration edit\n")
            return result

        manager.transfer = edit_during_apply
        with pytest.raises(APIError, match="plan_stale"):
            await apply(manager, pending)
        assert not h.runtimes[CID, PID].granted_permissions
        assert "approved_permissions" not in yaml.safe_load(path.read_bytes())["plugins"][PID]
        manager.transfer = transfer
        await apply(manager, await plan(manager, "approve"))
        await apply(manager, await plan(manager, "disable"))
        assert yaml.safe_load(path.read_bytes())["plugins"][PID] == {
            "enabled": False,
            "approved_permissions": [APPEARANCE, INBOUND],
            "config": {},
        }
    finally:
        await h.close()


async def test_disabling_enabled_plugin_without_record_keeps_record_absent(tmp_path):
    home, _, _, companion = make_home(tmp_path)
    plugin(home, PID, permissions=[APPEARANCE])
    binding = {"enabled": True, "config": {}}
    path = home / "companions" / CID / "companion.yaml"
    companion["plugins"][PID] = binding
    write_yaml(path, companion)
    manager = management(home)
    manager.svc.companions = [CID]
    h = managed_host(home, manager)
    try:
        await h.apply(h.plan_start(CID, PID).plan_id)
        await apply(manager, await plan(manager, "disable"))
        assert yaml.safe_load(path.read_bytes())["plugins"][PID] == {**binding, "enabled": False}
    finally:
        await h.close()


@pytest.mark.parametrize("active", [False, True], ids=["withdrawal", "active-stop"])
async def test_disable_repreview_cannot_revalidate_an_old_confirmation(short_tmp_path, active):
    home, _, _, companion = make_home(short_tmp_path)
    plugin(
        home,
        PID,
        SOURCE if active else "raise ImportError",
        permissions=[APPEARANCE],
        config={"type": "object", "properties": {"level": {"type": "integer"}}},
    )
    path = home / "companions" / CID / "companion.yaml"
    history = path.parent / "config-history"
    binding = {
        "enabled": True,
        "priority": 7,
        "approved_permissions": [APPEARANCE],
        "config": {"level": 4},
    }
    companion["plugins"][PID] = binding
    write_yaml(path, companion)
    manager = management(home)
    manager.svc.companions = [CID]
    manager.svc.rows[CID]["state"] = "running"
    h = managed_host(home, manager)
    try:
        started = await h.apply(h.plan_start(CID, PID).plan_id)
        assert started["enabled" if active else "failed"] == [PID]
        first = await plan(manager, "disable")
        old = {"plan_id": first["plan_id"]}
        binding["priority"] = 8
        write_yaml(path, companion)
        changed = path.read_bytes()
        assert load_home(home).valid

        async def reject_old():
            with pytest.raises(APIError, match="plan_stale"):
                await apply(manager, old)
            assert path.read_bytes() == changed and not history.exists()
            assert h.settings[CID]["plugins"][PID]["enabled"] and h.is_active(CID, PID) is active

        await reject_old()
        current = await plan(manager, "disable")
        assert current["configuration"] != first["configuration"]
        await reject_old()
        assert current["plan_id"] != old["plan_id"]
        assert (await plan(manager, "disable"))["plan_id"] == current["plan_id"]
        confirm, password, _ = await manager.policy(
            ROUTE + "/apply", {"cid": CID}, {"plan_id": current["plan_id"]}
        )
        assert confirm and not password and not current["permission_requests"]
        result = await apply(manager, current)
        assert result["stopped"] == ([PID] if active else [])
        assert result["patch"] == {"plugins": {PID: {"enabled": False}}}
        assert [p.read_bytes() for p in history.iterdir()] == [changed]
        assert yaml.safe_load(path.read_bytes())["plugins"][PID] == {**binding, "enabled": False}
    finally:
        await h.close()


async def test_failed_start_withdrawal_requires_fresh_confirmation_after_rollback(short_tmp_path):
    home, _, _, companion = make_home(short_tmp_path)
    plugin(home, PID, 'raise RuntimeError("fixture import failure")', permissions=[APPEARANCE])
    path = home / "companions" / CID / "companion.yaml"
    companion["plugins"][PID] = {"enabled": True, "config": {}}
    write_yaml(path, companion)
    original = path.read_bytes()
    history = path.parent / "config-history"
    manager = management(home)
    manager.svc.companions = [CID]
    manager.svc.rows[CID]["state"] = "running"
    manager.svc.notifications = SimpleNamespace(undelivered=0)
    h = managed_host(home, manager)
    try:
        assert (await h.apply(h.plan_start(CID, PID).plan_id))["failed"] == [PID]
        change = await plan(manager, "disable")
        patch = {"plugins": {PID: {"enabled": False}}}
        assert change["steps"] == (PID,) and change["config_patch"] == patch
        anchored = original.replace(b"fixture-reader:", b"fixture-reader: &binding")
        path.write_bytes(anchored)
        with pytest.raises(APIError, match="plan_stale"):
            await apply(manager, change)
        with pytest.raises(APIError, match="config_not_writable"):
            await apply(manager, await plan(manager, "disable"))
        assert path.read_bytes() == anchored and not history.exists()
        assert h.settings[CID]["plugins"][PID]["enabled"] and not manager.unsaved

        path.write_bytes(original)
        change = await plan(manager, "disable")
        preview = manager.writer.preview

        def concurrent_edit(*args):
            candidate = preview(*args)
            path.write_bytes(original + b"# changed during preview\n")
            return candidate

        manager.writer.preview = concurrent_edit
        with pytest.raises(APIError, match="plan_stale"):
            await apply(manager, change)
        assert h.settings[CID]["plugins"][PID]["enabled"] and not manager.unsaved
        manager.writer.preview = preview
        path.write_bytes(original)
        change = await plan(manager, "disable")
        candidates = []

        def reject():
            candidates.append((path.read_bytes(), [p.read_bytes() for p in history.iterdir()]))
            return False

        validate, manager.writer.validate = manager.writer.validate, reject
        with pytest.raises(APIError, match="applied_not_saved") as error:
            await apply(manager, change)
        manager.writer.validate = validate
        assert error.value.result["cause"] == "config_invalid_after_write"
        assert error.value.result["patch"] == patch
        assert not h.settings[CID]["plugins"][PID]["enabled"]
        assert (await manager.call("/status", {}, {}, {}, "GET"))["warnings"] == [
            {"companion_id": CID, "code": "applied_not_saved"}
        ]
        with pytest.raises(APIError, match="plan_stale"):
            await apply(manager, change)
        retry = await plan(manager, "disable")
        assert retry["plan_id"] != change["plan_id"]
        companion["plugins"][PID]["approved_permissions"] = [APPEARANCE]
        write_yaml(path, companion)
        changed = path.read_bytes()
        assert changed != original
        with pytest.raises(APIError, match="plan_stale"):
            await apply(manager, retry)
        assert (await plan(manager, "disable"))["errors"]
        assert path.read_bytes() == changed
        path.write_bytes(original)
        retry = await plan(manager, "disable")
        confirm, password, _ = await manager.policy(
            ROUTE + "/apply", {"cid": CID}, {"plan_id": retry["plan_id"]}
        )
        assert confirm and not password and not retry["permission_requests"]
        assert retry["steps"] == (PID,) and retry["config_patch"] == patch
        assert path.read_bytes() == original and not list(history.iterdir())
        result = await apply(manager, retry)
        assert result["patch"] == patch and result["stopped"] == []
        assert (await manager.call("/status", {}, {}, {}, "GET"))["warnings"] == []
        assert [p.read_bytes() for p in history.iterdir()] == [original]
        assert candidates == [(path.read_bytes(), [original])]
        assert yaml.safe_load(path.read_bytes())["plugins"][PID] == {"enabled": False, "config": {}}
        # External re-selection after a successful save is not an unsaved withdrawal.
        path.write_bytes(original)
        with pytest.raises(APIError, match="plan_stale"):
            await plan(manager, "disable")
        assert path.read_bytes() == original
    finally:
        await h.close()
