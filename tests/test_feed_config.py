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
        "share": "comics",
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
        ("share", "photos"),
        ("share_daily_limit", 0),
        ("share_daily_limit", 21),
        ("share_daily_limit", True),
    ],
)
def test_invalid_feed_configuration_identifies_field(tmp_path, field, value):
    home, repo, _, companion = make_home(tmp_path)
    companion["feed"] = {"account": companion["channels"][0]["account"], field: value}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert any(issue.pointer == f"/feed/{field}" for issue in report.errors)


@pytest.mark.parametrize("target", ["missing_group", "private_chat", "test_group"])
def test_feed_share_requires_registered_group(tmp_path, target):
    home, repo, instance, companion = make_home(tmp_path)
    instance["conversations"]["private_chat"] = {
        **instance["conversations"]["test_group"],
        "kind": "private",
    }
    write_yaml(home / "clytie.local.yaml", instance)
    companion["feed"] = {"account": companion["channels"][0]["account"], "share_to": [target]}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    issues = load_home(home, repo_root=repo).errors
    assert any(i.pointer == "/feed/share_to/0" for i in issues) == (target != "test_group")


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


@pytest.mark.parametrize(
    "visibility,restart", [("public", False), ("friends", False), ("self", False), ("public", True)]
)
async def test_feed_runs_through_bound_plugin_context_and_storage_owner(
    tmp_path, monkeypatch, visibility, restart
):
    import asyncio

    import yaml

    from clytie.backup.coordination import run_sync
    from clytie.clock import SystemClock
    from clytie.plugin_host.support import timed
    from clytie.sdk import FeedFeatures
    from clytie.sdk.testing import FakeChannel, MockClock
    from clytie.sdk.types import ChannelState, Receipt
    from clytie.supervisor.companion import Companion

    from .test_agent import event
    from .test_supervisor_startup import home_copy

    original = FakeChannel.features
    monkeypatch.setattr(
        FakeChannel,
        "features",
        lambda self: original(self).model_copy(
            update={
                "feed": FeedFeatures(
                    max_chars=300, max_images=0, visibilities=["public", "friends", "self"]
                )
            }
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
    data["feed"] = {
        "account": data["channels"][0]["account"],
        "visibility": visibility,
        "share_to": ["test_group"],
        "share": "all",
        "share_daily_limit": 1,
    }
    data.setdefault("boundary", {})["admission"] = "registered"
    data["plugins"]["social-feed"] = {"enabled": True, "config": {}}
    write_yaml(path, data)
    clock = MockClock()
    runtime = Companion(home, "companion_a", clock)
    try:
        assert await runtime.start()
        warnings = [
            msg
            for level, msg, fields in runtime.log.entries
            if level == "warning" and msg == "share_not_public"
        ]
        assert len(warnings) == (visibility != "public")
        feed = runtime.host.runtimes["companion_a", "social-feed"].ctx.feed
        assert (await feed.stats()).sent_today == 0
        if restart:
            inbound = event(runtime.agent, scene="public_group")
            account = data["feed"]["account"]
            inbound = inbound.model_copy(
                update={
                    "event_id": f"{account}:{inbound.message.ref.platform_message_id}",
                    "channel_id": account,
                    "conversation": inbound.conversation.model_copy(update={"channel_id": account}),
                    "message": inbound.message.model_copy(
                        update={
                            "ref": inbound.message.ref.model_copy(update={"channel_id": account}),
                            "sender": inbound.message.sender.model_copy(
                                update={"channel_id": account}
                            ),
                        }
                    ),
                }
            )
            ledger = runtime.kernel.ledger
            await run_sync(ledger, ledger.claim_inbound, inbound)
            waiting = asyncio.Event()
            from clytie.agent import feed_share

            wait = feed_share.timed

            async def observed_wait(operation, clock, seconds):
                waiting.set()
                return await wait(operation, clock, seconds)

            monkeypatch.setattr(feed_share, "timed", observed_wait)
        submitted = await feed.submit(topic="fiction", reason="minimum")
        assert submitted.status == "accepted"
        if restart:
            await timed(waiting.wait(), SystemClock(), 10)
            await runtime.stop()
            clock.advance(3600)
            runtime = Companion(home, "companion_a", clock)
            assert await runtime.start()
            feed = runtime.host.runtimes["companion_a", "social-feed"].ctx.feed
        await runtime.agent.drain()
        outcome = await feed.result(submitted.trace_id)
        assert outcome.status == "sent"
        assert len(posted) == (await feed.stats()).sent_today == 1
        audits = await run_sync(runtime.kernel.ledger, runtime.kernel.ledger.rows, "audit")
        assert any(r["kind"] == "feed.share.sent" for r in audits) == (
            visibility == "public" and not restart
        )
        if restart:
            records = await run_sync(runtime.kernel.ledger, runtime.kernel.ledger.rows, "record")
            assert not any(r.get("feed_share_of") for r in records)
            assert sum(r["kind"] == "feed.share.scheduled" for r in audits) == 1
        assert any(r.get("reason") == "share_not_public" for r in audits) == (
            visibility != "public"
        )
    finally:
        await runtime.stop()
