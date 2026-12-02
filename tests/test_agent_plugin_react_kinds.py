import pytest

from clytie.sdk.behavior import ReactOnly

from .test_agent import event, finish, make_agent


@pytest.mark.parametrize(
    "scene,kinds,expected",
    [
        ("owner_private", ["group"], False),
        ("public_group", ["group"], True),
        ("owner_private", None, True),
    ],
)
async def test_plugin_reaction_uses_channel_kinds_without_task_settings(
    tmp_path, monkeypatch, scene, kinds, expected
):
    agent, channel, model = await make_agent(tmp_path)
    try:
        features = channel.features().model_copy(update={"react_kinds": kinds})
        monkeypatch.setattr(channel, "features", lambda: features)
        agent.kernel.reactions.enabled = False
        original = agent.host.behavior

        async def behavior(companion_id, name, *args, **kwargs):
            if name == "before_attention":
                return ReactOnly(emoji="💤")
            return await original(companion_id, name, *args, **kwargs)

        monkeypatch.setattr(agent.host, "behavior", behavior)
        trace = await agent.receive(event(agent, scene=scene))
        await agent.drain()
        assert agent.ledger.get("record", trace)["exec_status"] == "ok"
        assert [intent["kind"] for intent in agent.ledger.intents(trace)] == (
            ["react"] if expected else []
        )
        assert bool(channel.reacts) is expected
        assert not channel.sent and not model.requests
    finally:
        await finish(agent)
