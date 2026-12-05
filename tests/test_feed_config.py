import pytest

from clytie.config import load_home

from .test_config import make_home, write_yaml


def test_real_conversation_ids_cannot_use_virtual_feed_prefix(tmp_path):
    home, repo, instance, _ = make_home(tmp_path)
    instance["conversations"]["feed:example"] = instance["conversations"].pop("test_group")
    write_yaml(home / "clytie.local.yaml", instance)
    report = load_home(home, repo_root=repo)
    assert any(issue.pointer == "/conversations/feed:example" for issue in report.errors)


def test_feed_defaults_apply_only_to_configured_companions(tmp_path):
    home, repo, _, companion = make_home(tmp_path)
    assert "feed" not in load_home(home, repo_root=repo).plugin_configs["companion_a"]["config"]
    account = companion["channels"][0]["account"]
    companion["feed"] = {"account": account}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert report.valid, report.to_dict()
    assert report.plugin_configs["companion_a"]["config"]["feed"] == {
        "account": account,
        "visibility": "public",
        "max_chars": 300,
        "scene": "public_group",
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("account", "missing_account"),
        ("visibility", "group"),
        ("max_chars", 0),
        ("max_chars", 2001),
        ("scene", "owner_private"),
        ("scene", "missing_scene"),
    ],
)
def test_invalid_feed_configuration_identifies_field(tmp_path, field, value):
    home, repo, _, companion = make_home(tmp_path)
    companion["feed"] = {"account": companion["channels"][0]["account"], field: value}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert any(issue.pointer == f"/feed/{field}" for issue in report.errors)


@pytest.mark.parametrize("with_feature", [False, True])
async def test_startup_rejects_unsupported_platform_or_visibility(
    tmp_path, monkeypatch, with_feature
):
    import yaml

    from clytie.sdk.testing import FakeChannel, MockClock
    from clytie.supervisor.companion import Companion, StartupBlocked

    from .test_supervisor_startup import home_copy

    home = home_copy(tmp_path)
    path = home / "companions/companion_a/companion.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["feed"] = {"account": data["channels"][0]["account"], "visibility": "self"}
    write_yaml(path, data)
    if with_feature:
        from clytie.sdk import FeedFeatures

        original = FakeChannel.features
        monkeypatch.setattr(
            FakeChannel,
            "features",
            lambda self: original(self).model_copy(
                update={"feed": FeedFeatures(max_chars=300, max_images=1, visibilities=["public"])}
            ),
        )
    runtime = Companion(home, "companion_a", MockClock())
    with pytest.raises(StartupBlocked) as error:
        await runtime.start()
    assert error.value.reason == "config_invalid"


async def test_feed_runs_through_bound_plugin_context_and_storage_owner(tmp_path, monkeypatch):
    import yaml

    from clytie.sdk import FeedFeatures
    from clytie.sdk.testing import FakeChannel, MockClock
    from clytie.sdk.types import ChannelState, Receipt
    from clytie.supervisor.companion import Companion

    from .test_supervisor_startup import home_copy

    original = FakeChannel.features
    monkeypatch.setattr(
        FakeChannel,
        "features",
        lambda self: original(self).model_copy(
            update={"feed": FeedFeatures(max_chars=300, max_images=0, visibilities=["public"])}
        ),
    )
    monkeypatch.setattr(
        FakeChannel, "state", lambda self: ChannelState(status="online"), raising=False
    )
    posted = []

    async def post(self, intent_id, text, images, visibility, cancel):
        posted.append(text)
        return Receipt(
            intent_id=intent_id, status="sent", at=clock.now(), platform_message_id="post_a"
        )

    monkeypatch.setattr(FakeChannel, "post_feed", post, raising=False)
    monkeypatch.setattr(FakeChannel, "delete_feed", post, raising=False)
    home = home_copy(tmp_path)
    path = home / "companions/companion_a/companion.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["feed"] = {"account": data["channels"][0]["account"]}
    data.setdefault("boundary", {})["admission"] = "registered"
    data["plugins"]["social-feed"] = {"enabled": True, "config": {}}
    write_yaml(path, data)
    clock = MockClock()
    runtime = Companion(home, "companion_a", clock)
    try:
        assert await runtime.start()
        feed = runtime.host.runtimes["companion_a", "social-feed"].ctx.feed
        assert (await feed.stats()).sent_today == 0
        submitted = await feed.submit(topic="fiction", reason="minimum")
        assert submitted.status == "accepted"
        await runtime.agent.drain()
        outcome = await feed.result(submitted.trace_id)
        assert outcome.status == "sent"
        assert len(posted) == (await feed.stats()).sent_today == 1
    finally:
        await runtime.stop()
