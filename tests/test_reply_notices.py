import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
import yaml

from clytie.agent.reply_notices import DEFAULT_TEXT, INSTRUCTION, read_state
from clytie.api.operations import companion_operation
from clytie.api.server import Server
from clytie.backup.source import capture_instance
from clytie.sdk.immutable import thaw
from clytie.sdk.testing import FakeChannel, MockClock
from clytie.sdk.types import ChannelState
from clytie.supervisor.common import Audit
from clytie.supervisor.companion import Companion

from .test_agent import finish, make_agent
from .test_api_management import management
from .test_appearance_api import request
from .test_backup_source import fictional
from .test_config import make_home, write_yaml
from .test_supervisor_startup import home_copy


async def test_generated_notices_in_instance_backup(tmp_path):
    home, clock = fictional(tmp_path)
    name = "companions/companion_a/state/reply_notices.json"
    path = home / name
    path.parent.mkdir(parents=True, exist_ok=True)
    state = b'{"version":1,"candidates":{"network_wait":["notice"],"fallback":[]}}'
    path.write_bytes(state)
    stage = tmp_path / "staging"
    result = await capture_instance(
        home, clock, stage, epoch="test", source_instance_id="fictional"
    )
    assert result["manifest"]["completeness"] == "complete", result["missing"]
    assert any(entry["path"] == name for entry in result["files"])
    assert (stage / name).read_bytes() == state


def response(**groups):
    return {"finish": "stop", "text": json.dumps(groups, ensure_ascii=False)}


@pytest.mark.parametrize(
    "wrapper",
    ["```json\n{}\n```", "以下是候选。\n{}\n以上是全部候选。", "没有返回任何候选对象。"],
    ids=["code_block", "explanation", "no_json"],
)
async def test_reply_notices_parse_model_text(tmp_path, wrapper):
    groups = {"network_wait": ["稍等"], "fallback": ["这条没回上"]}
    turn = response(**groups)
    turn["text"] = wrapper.format(turn["text"])
    agent, _, _ = await make_agent(tmp_path, turn)
    try:
        saved = await agent.reply_notices.generate(force=True)
        if "{}" in wrapper:
            assert saved["last_result"]["status"] == "ok"
            assert saved["candidates"] == groups
        else:
            assert saved["last_result"] == {"status": "failed", "reason": "invalid_response"}
    finally:
        await finish(agent)


async def test_reply_notices_filter_private_projection_metadata_and_usage(tmp_path):
    valid = ["留一", "留二", "留三", "留四", "留五"]
    turn = response(
        network_wait=[
            "",
            "长" * 31,
            "多\n行",
            "<标签>",
            "虚构敏感词",
            " 留一 ",
            "留一",
            *valid[1:],
            "留六",
            None,
        ],
        fallback=[],
    )
    agent, _, model = await make_agent(
        tmp_path,
        turn,
        changes={
            "replies": {"source": "generated"},
            "memory": {"private_scenes": ["owner_private", "stranger_private"]},
            "boundary": {"never_publish": ["虚构敏感词"]},
        },
    )
    try:
        service = agent.reply_notices
        root = service.persona_root
        saved = await service.generate()
        assert saved == read_state(root.parent)
        assert saved["version"] == 1
        assert saved["candidates"] == {"network_wait": valid, "fallback": []}
        assert saved["model"] == {"plugin": "fake-model", "name": None}
        assert (
            saved["persona_sha256"] == hashlib.sha256((root / "base.md").read_bytes()).hexdigest()
        )
        assert saved["generated_at"] == agent.clock.now().isoformat()
        assert saved["last_result"]["counts"]["network_wait"] == {
            "kept": 5,
            "dropped": 8,
            "reasons": {
                "length": 2,
                "characters": 2,
                "outbound": 1,
                "duplicate": 1,
                "limit": 1,
                "type": 1,
            },
        }
        (req,) = model.requests
        assert [m.parts[0].text.strip() for m in req.messages] == [INSTRUCTION, "Fictional persona"]
        assert not req.tools and req.budget.max_tool_rounds == 0
        usage = [r for r in agent.ledger.rows("audit") if r["kind"] == "model.usage"]
        assert len(usage) == 1 and usage[0]["purpose"] == "reply_notice"
        logs = json.dumps(agent.ledger.rows("audit"), ensure_ascii=False)
        assert all(s not in logs for s in [*valid, "虚构敏感词", "Fictional persona"])
        last = None
        for _ in range(20):
            text = await service.select("network_wait")
            assert text in valid and text != last
            service.sent("network_wait", text)
            last = text
        assert await service.select("fallback") == DEFAULT_TEXT["fallback"]
        agent.config["replies"]["network_wait_private"] = ""
        assert await service.select("network_wait") == ""
    finally:
        await finish(agent)


async def test_reply_notices_startup_fingerprints_manual_and_failure(tmp_path):
    good = response(network_wait=["候选"], fallback=["备用"])
    agent, _, model = await make_agent(
        tmp_path, *([good] * 4), {"finish": "stop", "text": "fictional malformed response"}, good
    )
    try:
        notices = agent.reply_notices
        await notices.generate()
        assert not model.requests
        # Explicit previews work with custom text selected.
        first = await notices.generate(force=True)
        assert first["last_result"]["status"] == "ok"
        assert await notices.select("network_wait") == DEFAULT_TEXT["network_wait"]
        agent.config["replies"] = {"source": "generated"}
        await notices.generate()
        assert len(model.requests) == 1
        path = notices.persona_root / "base.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace("private detail", "new detail"),
            encoding="utf-8",
        )
        await notices.generate()
        assert len(model.requests) == 2
        agent.host.unit_configs[agent.cid, "fake-model"] = [
            {"role": "model", "config": {"model": "fictional-model"}}
        ]
        await notices.generate()
        assert len(model.requests) == 3
        agent.config["model"]["plugin"] = "other-fake-model"
        previous = await notices.generate()
        assert len(model.requests) == 4
        failed = await notices.generate(force=True)
        assert failed["last_result"] == {"status": "failed", "reason": "invalid_response"}
        assert failed["candidates"] == previous["candidates"]
        assert failed["generated_at"] == previous["generated_at"]
        assert await notices.select("fallback") == "备用"
        notices.sent("fallback", "备用")
        assert await notices.select("fallback") == "备用"
        assert (await notices.generate())["last_result"]["status"] == "ok"
        await notices.generate()
        assert len(model.requests) == 6
    finally:
        await finish(agent)


async def test_startup_waits_for_online_then_checks_once(tmp_path, monkeypatch):
    home = home_copy(tmp_path)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_bytes())
    config["replies"] = {"source": "generated"}
    write_yaml(path, config)
    state = "connecting"
    monkeypatch.setattr(FakeChannel, "state", lambda channel: ChannelState(status=state))
    runtime = Companion(home, "companion_a", MockClock())
    try:
        assert await runtime.start()
        notices = runtime.agent.reply_notices
        assert read_state(notices.persona_root.parent) == {}
        await runtime.refresh_health()
        assert runtime._notice_start_pending
        completed = asyncio.Event()
        generate = notices.generate

        async def observed():
            try:
                return await generate()
            finally:
                completed.set()

        monkeypatch.setattr(notices, "generate", observed)
        state = "online"
        await runtime.refresh_health()
        await completed.wait()
        await runtime.refresh_health()
        # The default fake model returns ordinary text. One failed generation
        # must stay failed until another startup or an explicit request.
        assert notices.saved["last_result"] == {"status": "failed", "reason": "invalid_response"}
        requests = runtime.agent.model.requests
        assert sum(r.messages[0].parts[0].text == INSTRUCTION for r in requests) == 1
    finally:
        await runtime.stop()


async def test_reply_notices_api_auth_stopped_preview_staleness_and_safe_audit(tmp_path):
    home, _, _, config = make_home(tmp_path)
    agent, _, model = await make_agent(home, response(network_wait=["虚构候选"], fallback=[]))
    path = home / "companions/companion_a/companion.yaml"
    config["replies"] = {"fallback_private": "虚构配置"}
    write_yaml(path, config)
    backend = management(home)
    api = Server(home, agent.clock, backend, Audit(home, agent.clock))
    api.port = 8765
    route = "/api/v1/companions/companion_a/replies/notices"

    async def transfer(cid, op, args, timeout):
        runtime = SimpleNamespace(
            home=home, clock=agent.clock, cid=cid, agent=agent, host=agent.host
        )
        return await companion_operation(runtime, op, args)

    backend.svc.request = transfer
    try:
        assert (await request(api, "GET", route, bearer=False)).status == 401
        assert (await request(api, "POST", route + "/generate", bearer=False)).status == 401
        stopped = await request(api, "POST", route + "/generate")
        assert stopped.status == 409 and stopped.json["error"]["code"] == "companion_not_running"
        current = (await request(api, "GET", route)).json["result"]
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "schemas/api/reply_notices.json").read_bytes()
        )
        jsonschema.validate(thaw(current), schema)
        assert current["source"] == "custom" and current["fallback_private"] == "虚构配置"
        assert current["sources"] == {
            "source": "default",
            "network_wait_private": "default",
            "fallback_private": "companion",
        }
        assert not current["generated_at"] and not current["last_result"] and not model.requests
        backend.svc.rows["companion_a"]["state"] = "running"
        preview = await request(api, "POST", route + "/generate")
        assert preview.status == 200, preview.json
        jsonschema.validate(thaw(preview.json["result"]), schema)
        assert list(preview.json["result"]["candidates"]["network_wait"]) == ["虚构候选"]
        current = (await request(api, "GET", route)).json["result"]
        assert not current["model_changed"] and not current["persona_changed"]
        assert current["last_result"]["status"] == "ok"
        Path(agent.reply_notices.persona_root, "base.md").write_text("changed", encoding="utf-8")
        changed = (await request(api, "GET", route)).json["result"]
        assert changed["persona_changed"] and not changed["model_changed"]
        assert changed["generated_at"] == preview.json["result"]["generated_at"]
        assert (await request(api, "POST", route + "/generate", {"text": "私有字段"})).status == 400
        logs = api.audit.path.read_text(encoding="utf-8")
        assert "/replies/notices/generate" in logs and "companion_not_running" in logs
        assert all(text not in logs for text in ["虚构配置", "虚构候选", "私有字段"])
    finally:
        await finish(agent)
