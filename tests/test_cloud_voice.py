"""B12b. Only a transcriber with an effective upload grant may receive audio online."""

import json
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from clytie.abilities import build_ability_catalog
from clytie.agent.policy import text_parts
from clytie.cli import main
from clytie.config import load_home
from clytie.plugin_host.host import PluginFailure
from clytie.plugin_host.manifests import ManifestError, read_manifest
from clytie.sdk import CancelToken, __version__
from clytie.sdk.testing import MockClock
from clytie.sdk.types import MediaContent
from clytie.supervisor.companion import Companion

from .host_helpers import ROOT, plugin
from .test_agent import finish, make_agent
from .test_config import make_home, write_yaml
from .test_plugin_http import server
from .test_plugin_permission_approval import managed_host
from .test_voice_intake import make_voice, media, pcm, voice
from .test_webui_overview import board, management

PID = "fictional-transcriber"
CID = "companion_a"
UPLOAD = "audio.upload"
CREDENTIAL_FILE = "secret"
SOURCE = """
from clytie.sdk import Transcript

class Plugin:
    async def start(self, ctx):
        self.calls = 0

    async def stop(self):
        pass

    def create_transcriber(self):
        return self

    async def transcribe(self, audio, *, language, max_seconds, hints, cancel):
        self.calls += 1
        return Transcript(text="fictional-voice")
"""


def install(home, permissions):
    return plugin(
        home,
        PID,
        SOURCE,
        category="model",
        permissions=permissions,
        requires={"sdk": ">=0.36,<1.0"},
        contributes={"transcriber": {"factory": "create_transcriber"}},
    )


def test_upload_requires_transcriber(tmp_path):
    path = plugin(tmp_path, PID, permissions=[UPLOAD])
    with pytest.raises(ManifestError) as error:
        read_manifest(path, repo_root=ROOT)
    assert any("transcriber" in str(issue) for issue in error.value.issues)


def test_cloud_voice_sdk_and_catalog():
    assert __version__ == "0.38.0"
    catalog = json.loads((ROOT / "plugins/catalog.json").read_bytes())
    manifest = read_manifest(ROOT / "plugins/openai-transcribe/plugin.json", repo_root=ROOT)
    assert manifest.data["requires"]["sdk"] == ">=0.37,<1.0"
    assert set(manifest.data["permissions"]) == {"network", UPLOAD}
    assert "openai-transcribe" in json.dumps(catalog)
    fields = manifest.data["config"]["properties"]
    assert all(field["x-ui"]["label"] and field["x-ui"]["help"] for field in fields.values())
    assert fields["api_key_ref"]["x-ui"]["readonly"]
    assert (
        UPLOAD
        not in read_manifest(ROOT / "plugins/local-whisper/plugin.json", repo_root=ROOT).data[
            "permissions"
        ]
    )


@pytest.mark.parametrize("network", ["network", "network.public"])
@pytest.mark.parametrize("mode", ["undeclared", "pending", "approved"])
async def test_upload_gates_fetch_and_recognition(tmp_path, monkeypatch, network, mode):
    approved = mode == "approved"
    install(tmp_path, [network] if mode == "undeclared" else [network, UPLOAD])
    agent, channel, model = await make_voice(tmp_path)
    h = agent.host
    setting = {
        "enabled": True,
        "config": {},
        "approved_permissions": [UPLOAD] if mode != "pending" else [],
    }
    agent.config["plugins"][PID] = setting
    h.configure(CID, plugins={PID: setting})
    try:
        await h.apply(h.plan_start(CID, PID).plan_id)
        rt = h.runtimes[CID, PID]
        assert rt.status == "active"
        assert (UPLOAD in rt.granted_permissions) == approved
        notice = f"插件 {PID} 申请 audio.upload，需要确认"
        assert any(f.get("message") == notice for _, _, f in h.log.entries) == (mode == "pending")
        assert agent.ability_catalog().hears_audio == approved
        if mode == "pending":
            setting["approved_permissions"] = [UPLOAD]
            assert not agent.ability_catalog().hears_audio
        seen = []

        async def fetch(part, cancel, *, max_bytes):
            seen.append(True)
            return MediaContent(data=pcm(1), media_type="audio/wav")

        features = channel.features().model_copy(update={"supports_audio_fetch": True})
        monkeypatch.setattr(channel, "features", lambda: features)
        monkeypatch.setattr(channel, "fetch_media", fetch, raising=False)
        incoming = voice(agent)
        await agent.receive(incoming)
        await agent.drain()
        assert len(seen) == rt.plugin.calls == int(approved)
        if not approved:
            with pytest.raises(PluginFailure, match="permission_denied"):
                await h.invoke(
                    CID,
                    PID,
                    "transcriber",
                    "transcriber",
                    MediaContent(data=pcm(1), media_type="audio/wav"),
                    None,
                    60,
                    CancelToken(),
                    [],
                    method="transcribe",
                )
            assert rt.plugin.calls == 0
        assert (media(agent, incoming) is not None) == approved
        expected = "[语音：fictional-voice]" if approved else "[语音]"
        assert expected in "\n".join(text_parts(m.parts) for m in model.requests[-1].messages)
        assert "fictional-voice" not in str(agent.ledger.rows("audit"))
    finally:
        await finish(agent)


def test_local_whisper_hearing_needs_no_upload():
    local = read_manifest(ROOT / "plugins/local-whisper/plugin.json", repo_root=ROOT)
    config = {"audio": {"transcriber": local.id}, "plugins": {local.id: {"enabled": True}}}
    assert build_ability_catalog(config, {local.id: local.data}).hears_audio


async def test_undeclared_upload_status_and_board_have_no_approval(tmp_path, capsys, monkeypatch):
    home, _, _, companion = make_home(tmp_path)
    install(home, ["network.public"])
    companion["audio"] = {"transcriber": PID}
    companion["plugins"][PID] = {"enabled": True, "config": {}}
    write_yaml(home / "companions" / CID / "companion.yaml", companion)
    assert main(["status", "--home", str(home)]) == 0
    message = f"插件 {PID} 会联网，但没有申请 audio.upload，不能用来转写。需要插件先申请这项权限，再由你确认"
    assert message in capsys.readouterr().out
    items = await board(management(home, MockClock()))
    [item] = [i for i in items if message in i["text"]]
    assert item["level"] == "act" and item["action"]["type"] == "cli"
    companion_runtime = Companion(home, CID, MockClock())
    # End the startup probe immediately after the configuration notices, before opening storage.
    monkeypatch.setattr(
        companion_runtime.runtime, "open", AsyncMock(side_effect=RuntimeError("end probe"))
    )
    with pytest.raises(RuntimeError, match="end probe"):
        await companion_runtime._start()
    assert any(fields.get("message") == message for _, _, fields in companion_runtime.log.entries)
    await companion_runtime.host.close()


async def test_upload_pending_status_board_and_approval(tmp_path, capsys):
    home, _, _, companion = make_home(tmp_path)
    install(home, ["network", UPLOAD])
    path = home / "companions" / CID / "companion.yaml"
    companion["audio"] = {"transcriber": PID}
    setting = {"enabled": True, "config": {}}
    companion["plugins"][PID] = setting
    write_yaml(path, companion)
    assert main(["status", "--home", str(home)]) == 0
    notice = f"插件 {PID} 申请 audio.upload，需要确认"
    assert notice in capsys.readouterr().out
    api = management(home, MockClock())
    assert any(
        i["kind"] == "plugin_permission_pending"
        and notice in i["text"]
        and i["action"] == {"type": "plugin", "plugin": PID}
        for i in await board(api)
    )
    api.svc.companions = [CID]
    h = managed_host(home, api)
    try:
        await h.apply(h.plan_start(CID, PID).plan_id)
        route = "/companions/<cid>/plugins"
        plan = await api.plugin_call(route + "/plan", CID, {"op": "approve", "target": PID})
        assert (
            plan["permission_requests"][PID][UPLOAD] == "语音、她的名字和转写提示词会发给转写服务商"
        )
        applied = await api.plugin_call(route + "/apply", CID, {"plan_id": plan["plan_id"]})
        assert applied["restart_required"] and not h.allows_transcription(CID, PID)
    finally:
        await h.close()
    restarted = managed_host(home, api)
    try:
        await restarted.apply(restarted.plan_start(CID, PID).plan_id)
        assert restarted.allows_transcription(CID, PID)
    finally:
        await restarted.close()
    assert load_home(home).valid
    assert main(["status", "--home", str(home)]) == 0
    assert notice not in capsys.readouterr().out
    [resolved] = [
        i
        for i in await board(management(home, MockClock()))
        if i["kind"] == "plugin_permission_pending"
    ]
    assert resolved["level"] == "info" and resolved["action"] is None
    assert resolved["text"].startswith("已解决")


async def test_cloud_transcriber_loopback_and_private_audit(tmp_path, monkeypatch):
    pid = "openai-transcribe"
    key = "fictional-transcription-secret"
    hint = "虚构识别词丙"
    transcript = "虚构识别结果丁"
    data = pcm(1)
    requests = []

    async def endpoint(request):
        form = await request.multipart()
        parts = []
        async for field in form:
            parts.append((field.name, field.filename, bytes(await field.read())))
        requests.append((request.method, request.path, request.headers.get("Authorization"), parts))
        return web.json_response({"text": transcript})

    async with server(endpoint) as fake:
        setting = {
            "enabled": True,
            "approved_permissions": [UPLOAD],
            "config": {
                "base_url": str(fake.make_url("/v1/")),
                "model": "fictional-cloud-model",
                "api_key_ref": "audio_test",
            },
        }
        agent, channel, _ = await make_agent(
            tmp_path,
            changes={
                "audio": {"transcriber": pid, "language": "zh", "hints": [hint, "<skip>"]},
                "plugins": {pid: setting},
            },
        )
        h = agent.host
        try:
            (tmp_path / "secrets").mkdir(exist_ok=True)
            (tmp_path / "secrets" / "audio-test").write_text(key, encoding="utf-8")
            h.credentials = {"audio_test": {CREDENTIAL_FILE: "audio-test", "plugins": [pid]}}
            h.configure(CID, plugins={pid: setting})
            await h.apply(h.plan_start(CID, pid).plan_id)
            assert h.is_active(CID, pid)

            async def fetch(part, cancel, *, max_bytes):
                return MediaContent(data=data, media_type="audio/ogg")

            features = channel.features().model_copy(update={"supports_audio_fetch": True})
            monkeypatch.setattr(channel, "features", lambda: features)
            monkeypatch.setattr(channel, "fetch_media", fetch, raising=False)
            incoming = voice(agent)
            await agent.receive(incoming)
            await agent.drain()
            [(method, path, auth, fields)] = requests
            assert (method, path, auth) == ("POST", "/v1/audio/transcriptions", "Bearer " + key)
            assert fields == [
                ("model", None, b"fictional-cloud-model"),
                ("languages[]", None, b"zh-cn"),
                ("keywords[]", None, b"fictional_internal"),
                ("keywords[]", None, b"companion"),
                ("keywords[]", None, hint.encode()),
                ("file", "audio.wav", data),
            ]
            row = media(agent, incoming)
            assert row["transcript"] == transcript and row["duration_s"] == 1
            evidence = repr((agent.ledger.rows("audit"), agent.log.entries, h.log.entries))
            assert "audio.transcribed" in evidence and "transcription.finished" in evidence
            assert all(
                v not in evidence for v in (key, hint, transcript, "<skip>", "fictional-audio")
            )
        finally:
            await finish(agent)
