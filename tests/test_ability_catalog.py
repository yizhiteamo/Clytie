from types import SimpleNamespace

import pytest

from clytie.abilities import build_ability_catalog, tool_access
from clytie.agent.service import Agent

ROLES = ("owner", "peer", "member", "stranger")


def manifest(tools=(), **fields):
    return {
        "name": "示例操作",
        "summary": "执行示例操作",
        "category": "tool",
        "contributes": {"tools": tools},
        **fields,
    }


def tool(name, audience=ROLES, **fields):
    return {"name": name, "audience": audience, **fields}


def catalog(manifests, **settings):
    return build_ability_catalog(
        {
            "plugins": {name: {"enabled": True} for name in manifests},
            "permissions": {"owner": ["*"]},
            **settings,
        },
        manifests,
    )


def render(catalog, kind="group", *, owner=False, images=False, appearance=False):
    return catalog.render(
        kind, owner_private=owner, supports_images=images, has_appearance=appearance
    )


@pytest.mark.parametrize(
    ("audience", "permissions", "scope"),
    [
        (ROLES, {r: ["inspect"] for r in ROLES}, {}),
        (["owner", "peer"], {"owner": ["*"], "peer": ["inspect"], "member": ["inspect"]}, {}),
        (ROLES, {"owner": ["*"], "peer": ["*"], "stranger": ["inspect"]}, {"group": ["peer"]}),
        (
            ROLES,
            {r: ["inspect"] for r in ROLES},
            {"private": [], "group": ["owner", "peer"], "exclude": ["fictional_excluded"]},
        ),
    ],
)
def test_role_access_matches_runtime_reason(audience, permissions, scope):
    declaration = tool("inspect", audience)
    config = {"permissions": permissions, "tool_scopes": {"inspect": scope}}
    agent = object.__new__(Agent)
    agent.cid = "companion_a"
    agent.config = config
    agent.features = SimpleNamespace(supports_tools=True)
    agent.host = SimpleNamespace(registrations=lambda *_: [SimpleNamespace(key="inspect")])
    agent.declarations = lambda: {"inspect": ("example-tool", declaration)}
    access = tool_access(config, declaration)
    for kind, roles in [("group", access.group_roles), ("private", access.private_roles)]:
        for role in ROLES:
            actor = SimpleNamespace(role=role, actor_id="fictional_actor")
            reason = agent.reason(actor, "inspect", SimpleNamespace(kind=kind))
            if kind == "private" and role == "stranger":
                assert role not in roles
            else:
                assert (role in roles) == (reason is None)
    if scope.get("exclude"):
        actor = SimpleNamespace(role="peer", actor_id="fictional_excluded")
        assert agent.reason(actor, "inspect", SimpleNamespace(kind="group")) == "permission"
        assert "peer" in access.group_roles


def test_legacy_fallback_merges_within_plugin_by_both_role_sets():
    items = [tool("sample_b"), tool("sample_c"), tool("sample_a")]
    result = catalog(
        {"sample-tools": manifest(items), "plain-behavior": manifest(category="behavior")},
        permissions={r: [x["name"] for x in items] for r in ROLES},
        tool_scopes={"sample_c": {"private": ["owner"]}},
    )
    text = render(result, "private", owner=True)
    assert text.count("- 示例操作：执行示例操作。") == 2
    assert "私聊里只有主人能请你做，群里大家都能" in text
    assert "plain-behavior" not in text
    assert "core_" not in text


def test_public_and_hidden_legacy_tools_share_one_visible_summary():
    result = catalog(
        {"example-tools": manifest([tool("sample_a"), tool("sample_b")])},
        abilities={"public": ["sample_b"]},
    )
    assert result.hidden_private == {"sample_a"}
    for kind, owner in [("group", False), ("private", True)]:
        text = render(result, kind, owner=owner)
        assert text.count("- 示例操作：执行示例操作。") == 1
        assert "只有主人能请你做" in text
        assert "别人面前不提" not in text


@pytest.mark.parametrize("private_roles", [[], ["owner"]])
def test_group_members_and_strangers_are_everyone_without_peer(private_roles):
    sample = tool("read_sample", ability={"name": "读样例", "text": "读一段样例"})
    result = catalog(
        {"sample-tool": manifest([sample])},
        permissions={role: ["read_sample"] for role in ("owner", "member", "stranger")},
        tool_scopes={"read_sample": {"private": private_roles}},
    )
    group = render(result)
    owner_dm = render(result, "private", owner=True)
    assert "这里大家都能请你做。" in group
    assert "群里大家都能。" in owner_dm
    assert "另一位伴侣" not in group and "另一位伴侣" not in owner_dm


def test_group_tool_and_plugin_audience_use_their_own_wording():
    shared = tool("read_sample", ability={"name": "读样例", "text": "读一段样例"})
    top = {"name": "送问候", "text": "送出一句问候", "audience": ["peer", "member"]}
    result = catalog(
        {"sample-behavior": manifest([shared], ability=top)},
        permissions={"stranger": ["read_sample"], "member": ["read_sample"]},
    )
    group = render(result)
    assert "读样例：读一段样例。这里大家都能请你做。" in group
    assert "这里认识的人能请你做。" in render(result, "private")
    for kind in ("group", "private"):
        assert "送问候：送出一句问候。另一位伴侣、认识的人能请你做。" in render(result, kind)


def test_private_visibility_publication_and_scene_wording():
    sample = tool(
        "make_example", ability={"name": "画示例", "text": "画一张示例图", "note": "要一分钟"}
    )
    private = {"name": "讲故事", "text": "讲一个小故事"}
    manifests = {"example-tool": manifest([sample]), "story-behavior": manifest(ability=private)}
    hidden = catalog(manifests)
    assert hidden.private_names == hidden.hidden_private == {"make_example", "story-behavior"}
    for kind in ("private", "group"):
        assert "画示例" not in render(hidden, kind)
        assert "讲故事" not in render(hidden, kind)
    owner = render(hidden, "private", owner=True)
    assert "画示例：画一张示例图（要一分钟）。只有主人能请你做，别人面前不提。" in owner
    assert "讲故事：讲一个小故事。只有主人能请你做，别人面前不提。" in owner

    public = catalog(manifests, abilities={"public": ["make_example"]})
    assert public.hidden_private == {"story-behavior"}
    assert "画示例：画一张示例图（要一分钟）。这里只有主人能请你做。" in render(public)
    assert "别人面前不提" not in render(public)

    scoped = catalog(
        manifests,
        permissions={"member": ["make_example"]},
        tool_scopes={"make_example": {"group": []}},
    )
    assert "这里用不了，私聊里认识的人能请你做。" in render(scoped)


def test_core_conditions_and_configured_enabled_plugins():
    manifests = {
        "example-reader": manifest(category="model", contributes={"transcriber": {}}),
        "disabled-tool": manifest([tool("sample")]),
    }
    config = {
        "audio": {"transcriber": "example-reader"},
        "plugins": {"example-reader": {"enabled": True}, "disabled-tool": {"enabled": False}},
    }
    enabled = catalog(manifests, **config)
    assert enabled.names == set()
    text = render(enabled, images=True, appearance=True)
    assert [line.split("：")[0] for line in text.splitlines()[1:]] == [
        "- 看图",
        "- 听语音",
        "- 记事",
        "- 认出自己",
    ]
    assert "认出自己" not in render(enabled, images=True)
    assert "认出自己" not in render(enabled, appearance=True)
    assert "看图" not in render(enabled)
    assert "听语音" not in render(catalog(manifests, audio={"transcriber": "disabled-tool"}))
    config["plugins"]["example-reader"]["enabled"] = False
    assert "听语音" not in render(catalog(manifests, **config))


def test_no_roles_in_either_kind_is_private_and_cannot_be_used_even_if_public():
    sample = tool("read_sample", ability={"name": "读样例", "text": "读一段样例"})
    manifests = {"example-tool": manifest([sample])}
    scopes = {"read_sample": {"private": [], "group": []}}
    hidden = catalog(manifests, tool_scopes=scopes)
    assert hidden.hidden_private == hidden.unusable_names == {"read_sample"}
    assert "读样例" not in render(hidden)
    assert "读样例" not in render(hidden, "private")
    line = "- 读样例：读一段样例。现在私聊和群里都用不了。"
    assert line in render(hidden, "private", owner=True)
    published = catalog(manifests, tool_scopes=scopes, abilities={"public": ["read_sample"]})
    assert published.unusable_names == {"read_sample"}
    assert not published.hidden_private
    assert line in render(published)
    assert line in render(published, "private", owner=True)
    assert line in render(published, "private")


def test_channel_explicit_tools_follow_same_rules_as_tool_plugins():
    sample = tool("read_sample", ability={"name": "读样例", "text": "读一段样例"})
    manifests = {
        "example-channel": manifest(
            category="channel",
            contributes={"channel": {"factory": "open_channel"}, "tools": [sample]},
        )
    }
    config = {"channels": [{"plugin": "example-channel"}], "plugins": {}}
    shared = catalog(manifests, permissions={"member": ["read_sample"]}, **config)
    assert "- 读样例：读一段样例。这里认识的人能请你做。" in render(shared)
    assert len(render(shared).splitlines()) == 3
    private = catalog(manifests, **config)
    assert private.hidden_private == {"read_sample"}
    assert "读样例" not in render(private)
    assert "读样例" in render(private, "private", owner=True)


def test_budget_keeps_sorted_complete_rows_and_counts_only_visible_rows():
    tools = [
        tool(f"item_{i:03}", ability={"name": f"项目{i:03}", "text": "示" * 60})
        for i in reversed(range(101))
    ]
    hidden = tool("hidden_item", ["owner"], ability={"name": "私人项目", "text": "示例"})
    result = catalog(
        {"example-tools": manifest([*tools, hidden])},
        permissions={"owner": ["*"], "member": [x["name"] for x in tools]},
    )
    text = render(result)
    lines = text.splitlines()
    rows = lines[2:-1]
    assert len(text) <= 1500
    assert lines[-1] == f"还有 {101 - len(rows)} 项没列出"
    assert rows == [
        f"- 项目{i:03}：{'示' * 60}。这里主人、认识的人能请你做。" for i in range(len(rows))
    ]
    assert len(text) + len(rows[-1]) + 1 > 1500
