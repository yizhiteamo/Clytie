import re
from pathlib import Path

from clytie.plugin_host.manifests import discover

ROOT = Path(__file__).resolve().parents[1]


def test_official_manifests_load_with_major_sdk_ceiling():
    plugins = ROOT / "plugins"
    manifests = discover(plugins, repo_root=ROOT)
    assert set(manifests) == {path.parent.name for path in plugins.glob("*/plugin.json")}
    for manifest in manifests.values():
        sdk = manifest.data["requires"]["sdk"]
        assert re.fullmatch(r">=0\.\d+,<1\.0", sdk), manifest.id


def test_official_tool_and_behavior_abilities():
    manifests = discover(ROOT / "plugins", repo_root=ROOT)
    expected = {
        "image-gen": {"draw_image": "画图", "edit_image": "改图"},
        "comic-maker": {"draw_comic": "画漫画"},
        "web-tools": {"search_web": "搜索", "read_url": "读网页", "find_web_images": "搜图"},
        "news-feeds": {"recent_news": "看新闻"},
    }
    for plugin_id, names in expected.items():
        data = manifests[plugin_id].data
        tools = data["contributes"]["tools"]
        assert {tool["name"]: tool["ability"]["name"] for tool in tools} == names
        floor = {"image-gen": "0.37", "web-tools": "0.37", "comic-maker": "0.34"}.get(
            plugin_id, "0.28"
        )
        assert data["requires"]["sdk"] == f">={floor},<1.0"
    proactive = manifests["proactive-chat"].data
    assert proactive["ability"]["name"] == "主动聊天"
    assert proactive["ability"]["audience"] == ("owner",)
    for pid in ("chat-timing", "social-feed", "proactive-chat"):
        assert manifests[pid].data["requires"]["sdk"] == ">=0.35,<1.0"

    for plugin_id in ("chat-timing", "reply-form", "example-behavior", "echo-tool"):
        data = manifests[plugin_id].data
        assert "ability" not in data
        assert all("ability" not in tool for tool in data["contributes"].get("tools", ()))
