import pytest

from clytie.cli import main
from clytie.config import load_home
from clytie.plugin_host.manifests import ManifestError, read_manifest
from clytie.sdk import __version__
from clytie.sdk.testing import MockClock
from clytie.sdk.types import ChannelFeatures, MediaContent, VideoPart

from .host_helpers import ROOT, plugin
from .test_agent import finish, make_agent
from .test_config import make_home, write_yaml
from .test_watch_video import PID, TURN, WATCH, audits, context_text, video
from .test_webui_overview import board, management

CID = "companion_a"
SOURCE = """
from clytie.sdk import VideoInfo,VideoReading

class Plugin:
    async def start(self,ctx):
        pass
    async def stop(self):
        pass
    def create_reader(self):
        return self
    async def probe(self,video,*,cancel):
        return VideoInfo(duration_s=12)
    async def read(self,video,*,question,max_seconds,cancel):
        return VideoReading(text="fictional-clip",watched_s=max_seconds)
"""


def install(home, permissions):
    return plugin(
        home,
        PID,
        SOURCE,
        category="model",
        permissions=permissions,
        requires={"sdk": ">=0.40,<1.0"},
        contributes={"video_reader": {"factory": "create_reader"}},
    )


def test_sdk_video_compatibility_and_manifest(tmp_path):
    assert __version__ == "0.42.0"
    assert not ChannelFeatures(
        max_text_chars=100,
        supports_react=False,
        supports_quote=False,
        supports_card=False,
        media_limits={},
    ).supports_video_fetch
    assert VideoPart(raw_ref="fictional").duration_s is None
    with pytest.raises(ManifestError) as err:
        read_manifest(plugin(tmp_path, PID, permissions=["video.upload"]), repo_root=ROOT)
    assert any("video_reader" in str(issue) for issue in err.value.issues)
    assert (
        "video_reader"
        in read_manifest(ROOT / "plugins/openai-video/plugin.json", repo_root=ROOT).data[
            "contributes"
        ]
    )


@pytest.mark.parametrize("declared", [True, False])
async def test_video_notice_status_board(tmp_path, declared, capsys):
    home, _, _, cfg = make_home(tmp_path)
    install(home, ["network.public"] + (["video.upload"] if declared else []))
    cfg["video"] = {"reader": PID}
    cfg["tool_scopes"] = {WATCH.name: {"private": ["owner"]}}
    cfg["plugins"][PID] = {"enabled": True, "config": {}}
    write_yaml(home / "companions" / CID / "companion.yaml", cfg)
    assert load_home(home).valid
    assert main(["status", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "video.upload" in out and "tool_scope_unavailable" not in out
    items = await board(management(home, MockClock()))
    [item] = [i for i in items if "video.upload" in i["text"]]
    assert item["level"] == "act" and item["action"]["type"] == ("plugin" if declared else "cli")


@pytest.mark.parametrize("mode", ["approved", "pending", "undeclared", "offline"])
async def test_video_permission_host_and_ability(tmp_path, mode):
    online = mode != "offline"
    enabled = mode in {"approved", "offline"}
    install(
        tmp_path, ["network"] + ([] if mode == "undeclared" else ["video.upload"]) if online else []
    )
    a, c, m = await make_agent(tmp_path, TURN, changes={"video": {"reader": PID}})
    setting = {
        "enabled": True,
        "config": {},
        "approved_permissions": ["video.upload"] if mode == "approved" else [],
    }
    a.config["plugins"][PID] = setting
    h = a.host
    h.configure(CID, plugins={PID: setting})
    await h.apply(h.plan_start(CID, PID).plan_id)
    assert h.runtimes[CID, PID].status == "active"
    assert h.allows_video(CID, PID) == enabled
    features = c.features().model_copy(update={"supports_video_fetch": True})
    c.features = lambda: features
    seen = []

    async def fetch(part, cancel, *, max_bytes):
        seen.append(True)
        return MediaContent(data=b"synthetic", media_type="video/mp4")

    c.fetch_media = fetch
    await a.receive(video(a))
    await a.drain()
    assert len(seen) == int(enabled)
    assert (WATCH in m.requests[0].tools) == enabled
    assert ("能看别人发来的视频" in context_text(m.requests[0])) == enabled
    if enabled:
        assert audits(a)[0]["status"] == "ok"
        assert "fictional-clip" in context_text(m.requests[-1])
    else:
        assert "[视频]" in context_text(m.requests[0])
    await finish(a)


async def test_missing_ffmpeg_health_status_and_board(tmp_path, capsys):
    from clytie.supervisor.common import write

    home, *_ = make_home(tmp_path)
    api = management(home, MockClock())
    api.svc.rows[CID].update(state="running", warnings=["video_reader_unavailable"])
    write(home / "run/health.json", {"companions": api.svc.rows})
    assert main(["status", "--home", str(home)]) == 0
    assert "找不到 ffmpeg" in capsys.readouterr().out
    assert any("找不到 ffmpeg" in item["text"] for item in await board(api))


async def test_fetcher_config_and_disabled_notice(tmp_path, capsys):
    home, _, _, cfg = make_home(tmp_path)
    plugin(
        home,
        PID,
        contributes={"video_fetcher": {"factory": "build"}},
        permissions=["network.public"],
    )
    path = home / "companions" / CID / "companion.yaml"
    for value in ("echo-tool", 42):
        cfg["video"] = {"fetcher": value}
        write_yaml(path, cfg)
        assert not load_home(home).valid
    cfg["video"] = {"fetcher": PID}
    cfg["plugins"][PID] = {"enabled": False, "config": {}}
    write_yaml(path, cfg)
    assert main(["status", "--home", str(home)]) == 0
    assert "看链接的插件没有启用" in capsys.readouterr().out
    items = await board(management(home, MockClock()))
    assert any("看链接的插件没有启用" in item["text"] for item in items)


async def test_unavailable_fetcher_health_and_cleanup_notice(tmp_path, capsys):
    from clytie.supervisor.common import write

    home, *_ = make_home(tmp_path)
    api = management(home, MockClock())
    warnings = [
        "video_fetcher_unavailable",
        "video_cleanup:run/tmp/video/companion_a/fictional.download",
    ]
    api.svc.rows[CID].update(state="running", warnings=warnings)
    write(home / "run/health.json", {"companions": api.svc.rows})
    assert main(["status", "--home", str(home)]) == 0
    result = capsys.readouterr().out
    assert "看链接的插件不可用" in result and "fictional.download" in result
    assert any("看链接的插件不可用" in item["text"] for item in await board(api))
