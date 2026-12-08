"""假模型 → 生产 image-gen/资产后端 → fake-channel → 真实账本。"""

import base64
import json

import pytest

from clytie.agent.service import plugin_tool
from clytie.plugin_host.identity import IdentityResolver
from clytie.sdk.types import HttpResponse

from .host_helpers import enable
from .test_agent import event, finish, make_agent
from .test_appearance_requests import add_references, set_description

CREDENTIAL_FILE = "secret"


@pytest.mark.parametrize(
    "failed, role, with_self",
    [
        (False, "owner", None),
        (True, "owner", None),
        (False, "stranger", False),
        (False, "owner", True),
    ],
    ids=["owner_success", "owner_failure", "stranger_group_only", "self_current_only"],
)
async def test_image_gen_model_channel_ledger_and_secret_exclusion(
    tmp_path, failed, role, with_self
):
    arguments = {"prompt": "fictional blue bird"}
    if with_self is not None:
        arguments["with_self"] = with_self
    if with_self:
        add_references(tmp_path)
        set_description(tmp_path, "fictional portrait marker")
    agent, _, model = await make_agent(
        tmp_path,
        {
            "finish": "tool_calls",
            "tool_calls": [
                {
                    "call_id": "draw_a",
                    "tool": "draw_image",
                    "arguments": arguments,
                }
            ],
        },
        {"finish": "stop", "text": ""},
    )
    h = agent.host
    marker = "fictional-image-api-marker"
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/image.txt").write_text(marker, encoding="utf-8")
    h.credentials = {"image_test": {CREDENTIAL_FILE: "image.txt", "plugins": ["image-gen"]}}

    received = []

    class FakeHTTP:
        async def request(self, method, url, **kwargs):
            received.append((url, kwargs))
            assert marker in kwargs["headers"]["Authorization"]
            # 让回应发送任务获得执行机会，不进行真实网络请求。
            for _ in range(20):
                await agent.clock.sleep(0)
            payload = (
                {"error": {"code": "insufficient_quota", "message": marker}}
                if failed
                else {
                    "data": [
                        {
                            "b64_json": base64.b64encode(
                                b"\x89PNG\r\n\x1a\nfictional-image-bytes"
                            ).decode()
                        }
                    ]
                }
            )
            return HttpResponse(
                status=429 if failed else 200, headers={}, body=json.dumps(payload).encode()
            )

    prior = h.backends
    h.backends = lambda cid, pid: {
        **prior(cid, pid),
        **({"http": FakeHTTP()} if pid == "image-gen" else {}),
        **(
            {"identity": IdentityResolver("fake", "fake-channel", {})}
            if pid == "fake-channel"
            else {}
        ),
    }
    h.configure(
        agent.cid,
        plugins={
            "image-gen": {
                "config": {"backends": [{"model": "fictional-image", "api_key_ref": "image_test"}]}
            }
        },
    )
    await enable(h, "image-gen")
    agent.config["plugins"]["image-gen"] = {"enabled": True}
    await enable(h, "fake-channel")
    channel = next(r.implementation for r in h.registrations(agent.cid, "channel"))
    features = channel.features()
    channel.features = lambda: features.model_copy(
        update={"media_limits": {"image": {"max_bytes": 1024, "formats": ["image/png"]}}}
    )
    agent.kernel.delivery.channels["fake"] = channel
    try:
        incoming = event(agent)
        if role == "stranger":
            names = {"draw_image", "edit_image"}
            agent.config["permissions"]["stranger"] = sorted(names)
            agent.config["tool_scopes"] = {
                name: {"group": ["stranger"], "private": ["owner"]} for name in names
            }
            private = event(agent, role=role, scene="stranger_private")
            specs, _ = await agent.tools(private.conversation, private.message.sender)
            assert names.isdisjoint(spec.name for spec in specs)
            incoming = event(agent, role=role, scene="public_group", mention=True)
        trace = await agent.receive(incoming)
        await agent.drain()
        assert {"draw_image", "edit_image"} <= set(model.requests[0].callable_tools)
        ((url, http),) = received
        if with_self:
            assert url.endswith("/images/edits") and http["timeout_s"] == 120
            refs = [r for r in agent.appearance.references if r.state == "current"]
            assert len(refs) == 2
            body = http["body"]
            assert body.count(b'name="image[]"') == 2
            assert body.index(h.asset_store.read_resolved(refs[0].resolved)) < body.index(
                h.asset_store.read_resolved(refs[1].resolved)
            )
            assert b"fictional portrait marker" in body
            assert b"fictional portrait marker" not in repr(h.log.entries).encode()
            assert "fictional portrait marker" not in repr(agent.ledger.rows("invocation"))
        else:
            assert url.endswith("/images/generations")
            assert json.loads(http["body"])["prompt"] == arguments["prompt"]
        row = agent.ledger.get("record", trace)
        intents = agent.ledger.intents(trace)
        assert any(i["reaction_state"] == "running" for i in intents)
        # 工具失败改变最终回应，不改变任务完成状态；假模型仍返回空文本。
        final_state = "failed" if failed else "done"
        assert any(i["reaction_state"] == final_state for i in intents)
        assert not any(i["reaction_state"] == ("done" if failed else "failed") for i in intents)
        assert row["exec_status"] == "ok"
        assert row["delivery_status"] == ("none" if failed else "sent")
        assert (
            any(a.get("reaction_outcome") == "tool_failed" for a in agent.ledger.rows("audit"))
            == failed
        )
        if not failed:
            images = [
                part for intent in channel.sent for part in intent.parts if part.type == "image"
            ]
            assert len(images) == 1
            bound = h.asset_store.bind(agent.cid)
            assert (
                await bound.read(images[0].asset.asset_id)
                == b"\x89PNG\r\n\x1a\nfictional-image-bytes"
            )
        else:
            assert "quota_exceeded" in repr([request.model_dump() for request in model.requests])
        assert marker not in repr(h.log.entries)
        assert marker not in repr(agent.log.entries)
        assert marker not in repr([request.model_dump() for request in model.requests])
        assert marker not in "\n".join(agent.ledger.db.iterdump())
    finally:
        await finish(agent)


def test_with_self_definition_is_stable_across_appearance_approval():
    from .host_helpers import ROOT

    manifest = json.loads((ROOT / "plugins/image-gen/plugin.json").read_bytes())
    assert manifest["version"] == "0.3.1" and "appearance.read" in manifest["permissions"]
    for tool in manifest["contributes"]["tools"]:
        for grants in (set(), {"media.inbound.read"}):
            before = plugin_tool(tool, grants)
            assert (
                before.model_dump_json()
                == plugin_tool(tool, grants | {"appearance.read"}).model_dump_json()
            )
            assert before.parameters["properties"]["with_self"] == {
                "type": "boolean",
                "default": False,
            }


@pytest.mark.parametrize("plugin", ["image-gen", "comic-maker"])
def test_occlusion_tool_descriptions_and_stable_definitions(plugin):
    from .host_helpers import ROOT

    path = ROOT / "plugins" / plugin / "plugin.json"
    expected = {
        "image-gen": {"draw_image", "edit_image"},
        "comic-maker": {"draw_comic"},
    }

    def definitions():
        manifest = json.loads(path.read_bytes())
        grants = set(manifest["permissions"])
        return {
            item["name"]: plugin_tool(item, grants) for item in manifest["contributes"]["tools"]
        }

    first, second = definitions(), definitions()
    assert first.keys() == second.keys() == expected[plugin]
    for name, tool in first.items():
        assert tool.model_dump_json() == second[name].model_dump_json()
        if name == "draw_comic":
            anchor = "每格写清场景、动作和表情。"
            guidance = "服装或姿势会遮住角色的某些特征时，在那一格写清楚。"
        else:
            anchor = "画面里有你自己时，把 with_self 设为 true，会附上你的形象参考；只画其他事物时不用设。"
            guidance = "画到你自己时，在描述里写清服装和姿势会怎样遮住或带动你身上的特征，比如兜帽、斗篷和角、翅膀、尾巴的关系。"
        assert anchor + guidance in tool.description
        assert tool.description.count(guidance) == 1
