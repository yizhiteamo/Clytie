"""Independent manifest and configuration fixtures for the opt-in policy."""

import json

import pytest

from clytie.agent.web_sharing import public_source
from clytie.config import load_home
from clytie.plugin_host.manifests import ManifestError, read_manifest

from .test_config import make_home, write_yaml
from .test_host_discovery import ROOT, make_manifest


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "requires",
        "network.public",
        "assets.write",
        "heavy",
        "light",
        "required",
        "type",
        "default",
    ],
)
def test_alternate_source_contract(tmp_path, bad):
    tool = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())["contributes"][
        "tools"
    ][0]
    tool.update(
        name="fictional_page",
        heavy=bad == "heavy",
        light=bad != "light",
        web_image_source=True,
        supports_image_task=True,
    )
    params = tool["parameters"]
    params["properties"]["image_task"] = {
        "type": "string" if bad == "type" else "boolean",
        "default": bad == "default",
    }
    if bad == "required":
        params.setdefault("required", []).append("image_task")
    perms = [p for p in ("network.public", "assets.write") if p != bad]
    path = make_manifest(
        tmp_path,
        "alternate-page",
        contributes={"tools": [tool]},
        permissions=perms,
        requires={"sdk": ">=0.42,<1" if bad == "requires" else ">=0.43,<1"},
    )
    if bad:
        with pytest.raises(ManifestError):
            read_manifest(path, repo_root=ROOT)
    else:
        read_manifest(path, repo_root=ROOT)


SRC = {"plugin": "fictional-page", "tool": "lookup"}


@pytest.mark.parametrize("policy", [None, {}, {"sources": []}, {"sources": [SRC]}])
def test_source_absence_or_disabled_source_is_nonfatal(tmp_path, policy):
    home, repo, _, data = make_home(tmp_path)
    if policy is not None:
        data["web_image_sharing"] = policy
    write_yaml(home / "companions/companion_a/companion.yaml", data)
    report = load_home(home, repo_root=repo)
    assert report.valid, report.errors
    warnings = [n for n in report.dialogue_notices if n["code"] == "web_image_source_unavailable"]
    assert len(warnings) == int(bool(policy and policy["sources"]))


@pytest.mark.parametrize(
    "policy",
    [
        {"unknown": True},
        {"sources": [SRC, SRC]},
        {"sources": [{"plugin": "*", "tool": "*"}]},
        {"sources": [{"tool": "lookup"}]},
        {"scope": {"exclude": ["owner"]}},
        {"sources": "invalid"},
    ],
)
def test_sharing_configuration_errors_have_paths(tmp_path, policy):
    home, repo, _, data = make_home(tmp_path)
    data["web_image_sharing"] = policy
    write_yaml(home / "companions/companion_a/companion.yaml", data)
    report = load_home(home, repo_root=repo)
    assert any(e.pointer.startswith("/web_image_sharing") for e in report.errors)


def test_public_sources_remove_credentials_and_fragments():
    assert (
        public_source("https://fixture.example/p?id=2&tracking=3#part")
        == "https://fixture.example/p?id=2"
    )
    normal = "https://fixture.example/gallery/summer%20sky/sample.jpg?v=abc123&page=2"
    assert public_source(normal) == normal
    assert public_source("https://fixture.example/p?signature=fictional") == "fixture.example"
    for url in (
        "https://user:fictional@fixture.example/",
        "http://localhost/",
        "http://127.0.0.1/",
        "file:///fictional",
        "data:image/png,abc",
    ):
        assert not public_source(url)


def test_candidate_positions_and_mixed_turn_rejected():
    from clytie.sdk.testing import MockClock
    from clytie.sdk.testing.samples import sample_request
    from clytie.sdk.types import ChatMessage, ImagePart, ModelFeatures, ModelTurn

    req = sample_request(MockClock())
    message = ChatMessage(role="user", parts=[ImagePart(raw_ref="a"), ImagePart(raw_ref="b")])
    for n, i in ((1, 2), (2, 1), (2, 3)):
        with pytest.raises(ValueError):
            req.model_copy(
                update={
                    "messages": [message],
                    "reply_image_candidates": [
                        dict(number=1, image_index=1),
                        dict(number=n, image_index=i),
                    ],
                }
            )
    with pytest.raises(ValueError):
        ModelTurn(
            finish="stop",
            reply_images=[1],
            usage={},
            tool_calls=[dict(call_id="test", tool="lookup", arguments={})],
        )
    with pytest.raises(ValueError):
        ModelFeatures(
            supports_tools=True,
            supports_images=False,
            supports_image_reply=True,
            context_chars=4000,
            agent_type=False,
        )


async def test_restricted_delivery_revocation_inherited_by_children(tmp_path):
    import asyncio

    from clytie.assets import AssetStore
    from clytie.assets.store import AssetError, web_image_access
    from clytie.sdk import CancelToken
    from clytie.sdk.testing import MockClock

    from .test_web_sharing import picture

    store = AssetStore(tmp_path, MockClock())
    cid = "companion_a"
    platform = store.bind(cid, "fake-channel")
    refs = [
        await store.put(cid, picture(n), "image/png", "material_image", inbound_only=True)
        for n in (1, 2)
    ]
    done = asyncio.Event()

    async def delayed():
        await done.wait()
        with pytest.raises(KeyError):
            await platform.read(refs[0].asset_id)

    token = CancelToken()
    with web_image_access(cid, "fake-channel", refs[:1], token):
        child = asyncio.create_task(delayed())
        assert await platform.read(refs[0].asset_id) == picture(1)
        with pytest.raises(KeyError):
            await platform.read(refs[1].asset_id)
        with pytest.raises(AssetError):
            await platform.path(refs[0].asset_id)
        token.cancel("deadline")
        with pytest.raises(KeyError):
            await platform.read(refs[0].asset_id)
    done.set()
    await child


@pytest.mark.parametrize(
    "key,bad",
    [
        ("retention_days", 1.0),
        ("max_bytes", True),
        ("retention_days", 0),
        ("max_bytes", 2**64),
        ("unknown", 1),
    ],
)
def test_cache_config_types(tmp_path, key, bad):
    home, repo, _, data = make_home(tmp_path)
    path = home / "companions/companion_a/companion.yaml"
    data["web_image_cache"] = {"retention_days": 7, "max_bytes": 42}
    write_yaml(path, data)
    assert not load_home(home, repo_root=repo).errors
    data["web_image_cache"][key] = bad
    write_yaml(path, data)
    assert any(
        e.pointer.startswith("/web_image_cache") for e in load_home(home, repo_root=repo).errors
    )


@pytest.mark.parametrize(
    "use,light,valid",
    [
        ("material", False, True),
        ("product", False, True),
        ("product", True, False),
        ("other", False, False),
    ],
)
def test_tool_asset_use(tmp_path, use, light, valid):
    tool = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())["contributes"][
        "tools"
    ][0]
    tool.update(asset_use=use, light=light)
    path = make_manifest(
        tmp_path,
        "alternate-page",
        contributes={"tools": [tool]},
        permissions=["assets.write"],
        requires={"sdk": ">=0.43,<1"},
    )
    if valid:
        read_manifest(path, repo_root=ROOT)
    else:
        with pytest.raises(ManifestError):
            read_manifest(path, repo_root=ROOT)
