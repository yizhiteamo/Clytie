import pytest

from clytie.sdk.types import ChannelState, FeedFeatures, Receipt

from .test_agent import Channel, event, finish, make_agent
from .test_memory_agent import tool, write


class FeedChannel(Channel):
    def __init__(self, clock):
        super().__init__(clock)
        self.posts, self.deletes = [], []
        self.online = True
        self.post_status = "sent"

    def features(self):
        return (
            super()
            .features()
            .model_copy(
                update={
                    "feed": FeedFeatures(
                        max_chars=200, max_images=2, visibilities=["public", "friends", "self"]
                    )
                }
            )
        )

    def state(self):
        return ChannelState(status="online" if self.online else "offline")

    async def post_feed(self, intent_id, text, images, visibility, cancel):
        self.posts.append((text, list(images), visibility))
        return Receipt(
            intent_id=intent_id,
            status=self.post_status,
            at=self.clock.now(),
            platform_message_id="post_a" if self.post_status == "sent" else None,
        )

    async def delete_feed(self, intent_id, post_id, cancel):
        self.deletes.append(post_id)
        return Receipt(intent_id=intent_id, status="sent", at=self.clock.now())


@pytest.fixture
async def setup_agent(tmp_path):
    agents = []

    async def create(*turns, **config):
        agent, _, model = await make_agent(tmp_path, *turns, changes=config)
        agents.append(agent)
        channel = FeedChannel(agent.clock)
        agent.kernel.delivery.channels["fake"] = channel
        agent.config["feed"] = {
            "account": "fake",
            "scene": "public_group",
            "visibility": "public",
            "max_chars": 30,
        }
        agent.kernel.delivery.feed_config = agent.config["feed"]
        return agent, channel, model

    yield create
    for agent in agents:
        await finish(agent)


def stop(text):
    return {"finish": "stop", "text": text}


async def submit(agent, **options):
    return await agent.submit_feed(
        topic="fictional topic", reason="test_reason", plugin_id="social-feed", **options
    )


@pytest.mark.parametrize(
    "turns,expected,error",
    [
        ([""], None, None),
        (["fictional post"], "fictional post", None),
        (["x" * 31, "shortened"], "shortened", None),
        (["x" * 31, "x" * 31], None, "feed_too_long"),
        (["fictional_internal", "rewritten"], "rewritten", None),
        (["fictional_internal"] * 2, None, "outbound_blocked"),
    ],
)
async def test_feed_writing_context_and_delivery(setup_agent, turns, expected, error):
    agent, channel, model = await setup_agent(*(stop(t) for t in turns))
    submission = await submit(agent)
    assert submission.status == "accepted"
    await agent.drain()
    assert len(model.requests) == len(turns)
    assert channel.posts == ([(expected, [], "public")] if expected else [])
    assert not channel.sent
    rendered = str(model.requests[0].messages)
    assert all(s in rendered for s in ["fictional topic", "所有人都能看到", "最近的动态"])
    assert all(s not in rendered for s in ["fictional private detail", "test_reason"])
    record = agent.ledger.get("record", submission.trace_id)
    assert record["conversation_id"] is None and record["scene"] == "public_group"
    assert (record["error"] or {}).get("code") == error
    if not turns[0]:
        assert record["exec_status"] == "ok"
        assert "feed.declined" in [r["kind"] for r in agent.ledger.rows("audit")]


@pytest.mark.parametrize(
    "mode,status",
    [
        ("test_only", "not_admitted"),
        ("offline", "busy"),
        ("paused", "paused"),
        ("silenced", "paused"),
        ("unconfigured", None),
    ],
)
async def test_disabled_feed_paths_open_no_record(setup_agent, mode, status):
    agent, channel, model = await setup_agent()
    if mode == "offline":
        channel.online = False
    if mode == "paused":
        await agent.proactive_pause.set(True)
    if mode == "silenced":
        agent.kernel.delivery.silenced = True
    if mode == "test_only":
        agent.admission.mode = mode
    if mode == "unconfigured":
        del agent.config["feed"]
        with pytest.raises(ValueError):
            await submit(agent)
    else:
        assert (await submit(agent)).status == status
    assert not agent.ledger.rows("record") and not model.requests and not channel.posts


async def test_owner_feed_tools_gated_by_speaker_and_admission(setup_agent):
    agent, _, _ = await setup_agent()
    names = {"core_post_feed", "core_delete_feed"}
    for role in ("owner", "member"):
        incoming = event(agent, role=role, scene="public_group")
        specs, _ = await agent.tools(incoming.conversation, incoming.message.sender)
        assert ({s.name for s in specs} & names) == (names if role == "owner" else set())
    agent.admission.mode = "test_only"
    incoming = event(agent)
    specs, _ = await agent.tools(incoming.conversation, incoming.message.sender)
    assert not ({s.name for s in specs} & names)


async def test_test_only_denies_all_sources_and_direct_owner_tools(setup_agent):
    from clytie.agent.feed import owner_tool
    from clytie.sdk import CancelToken
    from clytie.sdk.types import ToolCall

    agent, channel, model = await setup_agent()
    agent.admission.mode = "test_only"
    for pid in ["social-feed", "example-behavior"]:
        result = await agent.submit_feed(topic="paper", reason="offline", tools=True, plugin_id=pid)
        assert result.status == "not_admitted"
    for name, args in [
        ("core_post_feed", {"text": "fiction"}),
        ("core_delete_feed", {"number": 1}),
    ]:
        call = ToolCall(tool=name, call_id="request", arguments=args)
        outcome = await owner_tool(
            agent, "trace", event(agent).message.sender, call, None, CancelToken()
        )
        assert outcome.error.code == "not_admitted"
    assert not (channel.posts or channel.deletes or model.requests or agent.ledger.rows("record"))


@pytest.mark.parametrize("mode", ["registered", "owner_present"])
async def test_configured_account_works_in_admitted_modes(setup_agent, mode):
    agent, channel, _ = await setup_agent(stop("paper"))
    agent.admission.mode = mode
    await submit(agent)
    await agent.drain()
    assert channel.posts == [("paper", [], "public")]


async def test_unknown_owner_post_is_not_repeated_by_another_model_round(setup_agent):
    first = tool("core_post_feed", text="paper")
    second = tool("core_post_feed", text="paper")
    second["tool_calls"][0]["call_id"] = "again"
    agent, channel, _ = await setup_agent(first, second, stop("结果待确认"))
    channel.post_status = "unknown"
    await agent.receive(event(agent))
    await agent.drain()
    assert channel.posts == [("paper", [], "public")]
    assert agent.ledger.feed_stats().sent_today == 1


async def test_owner_post_delete_resolves_snapshot_and_preserves_receipts(setup_agent):
    agent, channel, model = await setup_agent(
        tool("core_post_feed", text="纸船"),
        stop("发好了"),
        tool("core_delete_feed", number=1),
        stop("删好了"),
    )
    for _ in range(2):
        await agent.receive(event(agent))
        await agent.drain()
    assert channel.posts == [("纸船", [], "public")] and channel.deletes == ["post_a"]
    first, delete = [r for r in agent.ledger.rows("intent") if r["kind"] == "feed"]
    assert first["deleted_at"] and delete["delete_target"] == first["intent_id"]
    assert first["post_id"] == "post_a" and agent.ledger.feed_stats().sent_today == 1
    assert all(r["kind"] == "chat" for r in agent.ledger.rows("record"))
    await agent.receive(event(agent))
    await agent.drain()
    assert "已删除" in str(model.requests[-1].messages)


@pytest.mark.parametrize("bad", ["image", "privacy"])
async def test_owner_post_rejects_invalid_image_or_private_memory(setup_agent, bad):
    call = tool(
        "core_post_feed",
        text="虚构私密暗号蓝莓钟楼",
        **({"images": [42]} if bad == "image" else {}),
    )
    agent, channel, model = await setup_agent(call, stop("虚构私密暗号蓝莓钟楼"), stop("未发布"))
    write(agent, "虚构私密暗号蓝莓钟楼", visibility="private", explicit=True)
    await agent.receive(event(agent))
    await agent.drain()
    assert not channel.posts
    assert any(
        m.role == "tool" and ("invalid_image_number" in str(m) or "outbound_blocked" in str(m))
        for req in model.requests
        for m in req.messages
    )


async def test_projection_filters_visibility_before_context_and_freezes_numbers(setup_agent):
    agent, _, model = await setup_agent()
    for visibility in ("public", "friends", "self"):
        agent.config["feed"]["visibility"] = visibility
        model.turns.append(stop("fiction-" + visibility))
        await submit(agent)
        await agent.drain()
    for role, scene, private in [
        ("owner", "owner_private", True),
        ("member", "public_group", False),
        ("stranger", "stranger_private", False),
    ]:
        incoming = event(agent, role=role, scene=scene, mention=True)
        messages = await agent.context.build(incoming.conversation, incoming.message.sender, [], "")
        summary = next((str(m) for m in messages if "最近的动态" in str(m)), "")
        assert ("fiction-public" in summary) == (scene != "stranger_private")
        assert ("fiction-self" in summary) == private
        assert ("fiction-friends" in summary) == private
    await submit(agent)
    await agent.drain()
    prompt = str(model.requests[-1].messages)
    assert (
        "fiction-public" in prompt
        and "fiction-self" not in prompt
        and "fiction-friends" not in prompt
    )


@pytest.mark.parametrize("mode", ["test_only", "silenced", "shutdown"])
async def test_feed_rechecks_admission_immediately_before_delivery(setup_agent, mode):
    from clytie.sdk.types import ModelTurn

    async def change_mode(request, cancel):
        if mode == "test_only":
            agent.admission.mode = "test_only"
        elif mode == "silenced":
            agent.kernel.delivery.silenced = True
        else:
            agent.kernel.delivery.session_ending = True
        return ModelTurn(finish="stop", text="fiction", usage={})

    agent, channel, _ = await setup_agent(change_mode)
    assert (await submit(agent)).status == "accepted"
    await agent.drain()
    assert not channel.posts


async def test_feed_projection_is_shared_by_injection_recall_and_plugin_view(setup_agent):
    from clytie.agent.feed import FeedScene
    from clytie.plugin_host.memory import bind_scene, memory_view
    from clytie.sdk import CancelToken
    from clytie.sdk.types import ToolCall

    agent, _, _ = await setup_agent()
    labels = [
        "public collection paper",
        "relationship collection leaf",
        "private collection note",
        "group collection sky",
    ]
    for label, vis in zip(labels, ["public", "relationship", "private"]):
        write(agent, label, visibility=vis, explicit=True)
    write(agent, labels[3], conversation_id="test_group", explicit=True)
    scene = FeedScene("public_group", "fake")
    plugin_memory = memory_view(agent.memory.store, {"memory.read.private"})
    with bind_scene(scene.scene, writing_feed=True):
        prompt = await agent.memory.build("trace", scene, "collection")
        result = await agent.memory.execute(
            "trace",
            scene,
            None,
            ToolCall(call_id="recall_a", tool="core_recall", arguments={"query": "collection"}),
            CancelToken(),
        )
        with bind_scene(scene.scene):
            rows = await plugin_memory.search("collection")
        for rendered in [str(prompt), result.content, str(rows)]:
            assert labels[0] in rendered
            assert all(label not in rendered for label in labels[1:])
    with bind_scene("public_group", "test_group"):
        normal = await plugin_memory.search("collection")
        assert {row.content for row in normal} == {labels[0], labels[1], labels[3]}


async def test_only_one_feed_can_be_written_and_unknown_is_counted(setup_agent):
    import asyncio

    from clytie.sdk.types import ModelTurn

    release = asyncio.Event()

    async def slow(req, cancel):
        await release.wait()
        return ModelTurn(text="fiction", finish="stop", usage={})

    agent, channel, model = await setup_agent(slow)
    channel.post_status = "unknown"
    first, second = await asyncio.gather(submit(agent), submit(agent))
    assert {first.status, second.status} == {"accepted", "busy"}
    release.set()
    await agent.drain()
    assert agent.ledger.feed_stats().sent_today == 1
    assert len(channel.posts) == len(model.requests) == 1


@pytest.mark.parametrize("source", ["generated", "web", "chat"])
async def test_owner_publishes_current_image_by_number(tmp_path, monkeypatch, source):
    from clytie.sdk.types import ToolResult

    from .test_agent_materials import ARTICLE, tool_round
    from .test_tool_image_inputs import assembled, message, tool_turn
    from .test_vision_image import encoded_image
    from .test_web_image_context import start_web_reader

    agent, model, caller, _ = await assembled(tmp_path)
    channel = agent.kernel.delivery.channels["fake"]
    feed = FeedChannel(agent.clock)
    features = channel.features().model_copy(update={"feed": feed.features().feed})
    monkeypatch.setattr(channel, "features", lambda: features)
    monkeypatch.setattr(channel, "post_feed", feed.post_feed, raising=False)
    agent.config["feed"] = agent.kernel.delivery.feed_config = {
        "account": "fake",
        "scene": "public_group",
        "max_chars": 100,
        "visibility": "public",
    }
    try:
        if source == "web":
            expected = await start_web_reader(agent, monkeypatch)
            model.turns.append(tool_round("read_url", {"url": ARTICLE["url"]}))
        else:
            expected = encoded_image("PNG", color="red")
        if source == "generated":

            async def produce(plan, inv, cancel):
                ref = await caller.ctx.asset_writer.put(expected, "image/png", "tool")
                return ToolResult(
                    call_id=plan.data["call_id"], status="ok", content="", data={}, assets=[ref]
                )

            caller.run_tool = produce
            model.turns.append(tool_turn())
        model.turns.extend([tool("core_post_feed", text="paper", images=[1]), stop("done")])
        await message(agent, "red" if source == "chat" else None)
        [(body, [image], visibility)] = feed.posts
        import hashlib

        assert image.asset_id == hashlib.sha256(expected).hexdigest()
        assert (body, visibility) == ("paper", "public")
    finally:
        await finish(agent)
