import asyncio
import json
from dataclasses import replace
from datetime import timedelta, timezone

import pytest

from clytie.agent.feed import INSTRUCTION
from clytie.agent.policy import text_parts
from clytie.sdk import CancelToken
from clytie.sdk.types import ChannelState, FeedFeatures, Receipt, ToolCall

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
        agent.feed_shares.stopping.set()
        await finish(agent)


def stop(text):
    return {"finish": "stop", "text": text}


async def submit(agent, **options):
    return await agent.submit_feed(
        topic="fictional topic", reason="test_reason", plugin_id="social-feed", **options
    )


async def test_owner_post_control_word_reports_empty_and_continues(setup_agent):
    agent, channel, model = await setup_agent(
        tool("core_post_feed", text="NO_REPLY"), stop("虚构答复")
    )
    await agent.receive(event(agent))
    await agent.drain()
    assert any(m.role == "tool" and "empty_text" in str(m) for m in model.requests[-1].messages)
    assert not channel.posts and [text_parts(i.parts) for i in channel.sent] == ["虚构答复"]
    rows = agent.ledger.rows("audit")
    assert [r["conversation_kind"] for r in rows if r["kind"] == "outbound.control_word"] == [
        "feed"
    ]
    assert not any(r["kind"] == "feed.declined" for r in rows)


async def test_feed_control_word_declines_even_with_picture(setup_agent, monkeypatch):
    from .test_vision_image import encoded_image

    agent, channel, model = await setup_agent(
        tool("echo", text="paper"), stop("NO_REPLY"), proactive={"tools": {"echo": {"daily": 1}}}
    )
    image = await agent.host.asset_store.put(
        agent.cid, encoded_image("PNG"), "image/png", "fixture"
    )
    capability = agent.host.registrations(agent.cid, "tool")[0].implementation
    execute = capability.execute

    async def draw(plan, inv, cancel):
        result = await execute(plan, inv, cancel)
        return result.model_copy(update={"assets": [image]})

    monkeypatch.setattr(capability, "execute", draw)
    await submit(agent, tools=True)
    await agent.drain()
    assert len(model.requests) == 2 and not channel.sent and not channel.posts
    assert any(i["result"]["assets"] for i in agent.ledger.rows("invocation"))
    rows = agent.ledger.rows("audit")
    assert [r["conversation_kind"] for r in rows if r["kind"] == "outbound.control_word"] == [
        "feed"
    ]
    assert sum(r["kind"] == "feed.declined" for r in rows) == 1


async def test_public_feed_shares_once_per_group_without_audit_content(setup_agent):
    agent, channel, model = await setup_agent(stop("paper lantern"), stop(""), stop(""))
    agent.config["feed"].update(share="all", share_to=["test_group", "test_group", "other_group"])
    other = dict(agent.admission.conversations["test_group"])
    agent.instance["conversations"]["other_group"] = agent.admission.conversations[
        "other_group"
    ] = other
    source = (await submit(agent)).trace_id
    await agent.drain()
    assert sorted(i.conversation_id for i in channel.sent) == ["other_group", "test_group"]
    assert all(text_parts(i.parts) == "paper lantern" for i in channel.sent)
    assert len(model.requests) == 3
    posts = agent.ledger.intents(source)
    for intent in channel.sent:
        record = agent.ledger.get("record", intent.trace_id)
        assert record["feed_share_of"] == posts[0]["intent_id"]
        assert record["requester"] is None and record["origin"] == "proactive"
        assert record["model_calls"] == 1
    audits = [r for r in agent.ledger.rows("audit") if r["kind"].startswith("feed.share.")]
    assert sorted(r["kind"] for r in audits) == sorted(
        ["feed.share.scheduled", "feed.share.lead", "feed.share.sent"] * 2
    )
    assert "paper lantern" not in str(audits)
    conversation = event(agent, scene="public_group").conversation
    history = await agent.context.build(conversation, None, [], "")
    assert any(m.role == "assistant" and "paper lantern" in text_parts(m.parts) for m in history)


@pytest.mark.parametrize("visibility", ["friends", "self"])
async def test_nonpublic_feed_audits_skip_without_scheduling(setup_agent, visibility):
    agent, channel, model = await setup_agent(stop("folded star"))
    agent.config["feed"].update(share="all", share_to=["test_group"], visibility=visibility)
    await submit(agent)
    await agent.drain()
    assert len(channel.posts) == len(model.requests) == 1 and not channel.sent
    [audit] = [r for r in agent.ledger.rows("audit") if r["kind"].startswith("feed.share.")]
    assert (audit["kind"], audit["reason"]) == ("feed.share.skipped", "share_not_public")


@pytest.mark.parametrize("source", ["owner", "unknown", "no_targets", "comics_without_image"])
async def test_ineligible_feed_creates_no_group_delivery(setup_agent, source):
    turns = (
        [tool("core_post_feed", text="paper"), stop("done")]
        if source == "owner"
        else [stop("paper")]
    )
    agent, channel, model = await setup_agent(*turns)
    agent.config["feed"].update(
        share_to=[] if source == "no_targets" else ["test_group"],
        share="comics" if source == "comics_without_image" else "all",
    )
    if source == "owner":
        await agent.receive(event(agent))
    else:
        if source == "unknown":
            channel.post_status = "unknown"
        await submit(agent)
    await agent.drain()
    assert len(channel.posts) == 1
    assert len(model.requests) == len(turns)
    assert not any(intent.conversation_id == "test_group" for intent in channel.sent)
    assert not any(r["kind"].startswith("feed.share.") for r in agent.ledger.rows("audit"))


@pytest.mark.parametrize("first_image_status", ["sent", "unknown"])
async def test_draw_comic_feed_shares_final_pages_in_order(
    setup_agent, monkeypatch, first_image_status
):
    from clytie.sdk.types import ToolResult

    from .host_helpers import enable
    from .test_vision_image import encoded_image

    panel = {"scene": "纸船", "characters": [], "dialogue": []}
    agent, channel, model = await setup_agent(
        tool("draw_comic", title="纸港", pages=[{"panels": [panel]}]),
        stop("纸港"),
        stop("  [图片 #1]小船靠岸啦  "),
        proactive={"tools": {"draw_comic": {"daily": 1}}},
    )
    settings = {
        "comic-maker": {},
        "image-gen": {
            "config": {"backends": [{"model": "fictional-image", "api_key_ref": "test_key"}]}
        },
    }
    agent.host.configure(agent.cid, plugins=settings)
    await enable(agent.host, "comic-maker")
    agent.config["plugins"].update(dict.fromkeys(settings, {"enabled": True}))
    agent.config["feed"]["share_to"] = ["test_group"]
    images = [
        await agent.host.asset_store.put(
            agent.cid, encoded_image("PNG", color=c), "image/png", "fixture"
        )
        for c in ["green", "blue", "red"]
    ]
    comic = next(r for r in agent.host.registrations(agent.cid, "tool") if r.key == "draw_comic")

    async def draw(plan, inv, cancel):
        return ToolResult(call_id="comic", status="ok", content="画好了", data={}, assets=images)

    monkeypatch.setattr(comic.implementation, "execute", draw)
    send = channel.send

    async def deliver(intent, cancel):
        receipt = await send(intent, cancel)
        if len(channel.sent) == 2:
            return receipt.model_copy(update={"status": first_image_status})
        return receipt

    monkeypatch.setattr(channel, "send", deliver)
    await submit(agent, tools=True)
    await agent.drain()
    assert channel.posts == [("纸港", images[:2], "public")]
    expected = images[:2] if first_image_status == "sent" else images[:1]
    assert text_parts(channel.sent[0].parts) == "小船靠岸啦\n\n纸港"
    assert [p.asset for i in channel.sent[1:] for p in i.parts] == expected
    assert len(model.requests) == 3 and len({i.trace_id for i in channel.sent}) == 1
    request = model.requests[-1]
    assert all(p.type == "text" for m in request.messages for p in m.parts)
    assert "2 张图" in str(request.messages)
    conversation = event(agent, scene="public_group").conversation
    history = await agent.context.build(conversation, None, [], "")
    lines = [text_parts(m.parts) for m in history if m.role == "assistant"]
    assert len(lines) == len(channel.sent)
    assert "（你把刚发的动态分享到了群里）小船靠岸啦" in lines[0]
    assert all("你把刚发的动态" not in line for line in lines[1:])


@pytest.mark.parametrize(
    "arrangement,expected",
    [
        ("comic", [2, 1]),
        ("other_tool", []),
        ("comic_truncated", []),
        ("all", [1, 2]),
        ("bytes", [1, 1, 1]),
    ],
)
async def test_share_uses_published_tool_products_and_channel_limits(
    setup_agent, monkeypatch, arrangement, expected
):
    from clytie.agent.image_context import ImageContext
    from clytie.kernel.feed import FeedIntent
    from clytie.sdk.types import AssetRef

    agent, channel, model = await setup_agent(stop(""))
    agent.config["feed"].update(
        share_to=["test_group"], share="all" if arrangement == "all" else "comics"
    )
    features = channel.features().model_copy(update={"max_images_per_message": 2})
    monkeypatch.setattr(channel, "features", lambda: features)
    products = [
        AssetRef(
            asset_id=letter * 64,
            media_type="image/png",
            origin="fixture",
            size=600 if arrangement == "bytes" else 20,
        )
        for letter in "abc"
    ]
    images = ImageContext(5)
    first = 1 if arrangement == "all" else 2 if arrangement == "comic_truncated" else 0
    images.register_products("illustration", products[:first])
    images.register_products("strip", products[first:])
    published = products[:2] if arrangement == "comic_truncated" else products
    post = FeedIntent(
        intent_id="a" * 32,
        trace_id="b" * 32,
        companion_id=agent.cid,
        channel_id="fake",
        visibility="public",
        parts=[
            {"type": "text", "text": "paper panels"},
            *({"type": "image", "asset": p} for p in published),
        ],
    )
    await agent.feed_shares.schedule(
        post, images.products, set() if arrangement == "other_tool" else {"strip"}
    )
    await agent.drain()
    if expected:
        assert text_parts(channel.sent[0].parts) == "paper panels"
        assert [len(intent.parts) for intent in channel.sent[1:]] == expected
        assert [p.asset for i in channel.sent[1:] for p in i.parts] == published
    else:
        assert not channel.sent
    assert len(model.requests) == int(bool(expected))


@pytest.mark.parametrize(
    "outcome",
    [
        "quiet",
        "busy",
        "restart",
        "test_only",
        "not_registered",
        "silenced",
        "paused",
        "shutdown_before_send",
        "outbound_blocked",
    ],
)
async def test_wait_and_skip_by_group_with_mock_clock(setup_agent, monkeypatch, outcome):
    from clytie.clock import SystemClock
    from clytie.plugin_host.support import timed

    agent, channel, model = await setup_agent(stop("paper clock"))
    agent.config["feed"].update(share="all", share_to=["test_group"])

    def inbound():
        agent.ledger.claim_inbound(event(agent, role="member", scene="public_group"))

    inbound()
    minute = asyncio.Queue()
    sleep = agent.clock.sleep

    async def observe_sleep(seconds):
        if seconds == 60 and any(
            r["kind"] == "feed.share.scheduled" for r in agent.ledger.rows("audit")
        ):
            minute.put_nowait(None)
        await sleep(seconds)

    monkeypatch.setattr(agent.clock, "sleep", observe_sleep)
    await submit(agent)
    await timed(minute.get(), SystemClock(), 5)
    assert not channel.sent and len(agent.ledger.rows("record")) == 1
    assert len(model.requests) == 1
    if outcome == "restart":
        agent.shutting_down = True
        agent.feed_shares.stopping.set()
        await agent.drain()
        agent.ledger.restart()
        agent.clock.advance(3600)
        assert len(agent.ledger.rows("record")) == 1 and not channel.sent
        assert all(i["kind"] == "feed" for i in agent.ledger.rows("intent"))
        assert len(model.requests) == 1
        return
    if outcome == "test_only":
        agent.admission.mode = "test_only"
    elif outcome == "not_registered":
        agent.admission.conversations.pop("test_group")
    elif outcome == "silenced":
        agent.kernel.delivery.silenced = True
    elif outcome == "paused":
        await agent.proactive_pause.set(True)
    elif outcome == "shutdown_before_send":
        agent.shutting_down = True
    elif outcome == "outbound_blocked":

        async def privacy(text, scene):
            assert text == "paper clock" and scene == "public_group"
            return {"privacy": ["fixture"]}

        monkeypatch.setattr(agent.outbound, "check", privacy)
    ticks = 30 if outcome == "busy" else 2 if outcome == "quiet" else 1
    for index in range(ticks):
        if outcome == "busy":
            inbound()
        agent.clock.advance(60)
        if index + 1 < ticks:
            await timed(minute.get(), SystemClock(), 5)
            assert not channel.sent
    await agent.drain()
    if outcome in {"quiet", "busy"}:
        assert len(model.requests) == 2
        assert len(channel.sent) == 1
    else:
        assert len(model.requests) == 1
        assert not channel.sent
        assert any(r.get("reason") == outcome for r in agent.ledger.rows("audit"))


@pytest.mark.parametrize("present", [[False], [True, False], [True, True]])
async def test_owner_membership_is_fresh_at_platform_call(setup_agent, monkeypatch, present):
    agent, channel, model = await setup_agent(stop("paper bird"))
    agent.admission.mode = "owner_present"
    agent.config["feed"].update(share="all", share_to=["test_group"])
    features = channel.features().model_copy(update={"supports_membership": True})
    monkeypatch.setattr(channel, "features", lambda: features)
    queried = []

    async def member(cid, actor):
        queried.append((cid, actor))
        return present[len(queried) - 1]

    monkeypatch.setattr(channel, "is_member", member, raising=False)
    await submit(agent)
    await agent.drain()
    assert queried == [("test_group", "owner")] * len(present)
    assert len(model.requests) == 1 + int(present[0])
    assert bool(channel.sent) == present[-1]
    if not present[-1]:
        assert any(r.get("reason") == "owner_absent" for r in agent.ledger.rows("audit"))


@pytest.mark.parametrize("status", ["sent", "unknown"])
async def test_daily_share_limit_counts_once_through_local_midnight(
    setup_agent, monkeypatch, status
):
    agent, channel, model = await setup_agent(*[stop("paper star")] * 5)
    agent.clock.local_tz = timezone(timedelta(hours=8))
    agent.clock.advance(16 * 3600 - 1)
    agent.config["feed"].update(share="all", share_to=["test_group"], share_daily_limit=1)
    calls = []

    async def send(intent, cancel):
        calls.append(intent)
        return Receipt(intent_id=intent.intent_id, at=agent.clock.now(), status=status)

    monkeypatch.setattr(channel, "send", send)
    for index, expected_calls in enumerate([1, 1, 2], 1):
        if index == 3:
            agent.clock.advance(1)
        await submit(agent)
        await agent.drain()
        assert len(calls) == expected_calls
        assert len(model.requests) == index + expected_calls
    assert len(agent.ledger.rows("attempt")) == 5
    assert any(r.get("reason") == "daily_limit" for r in agent.ledger.rows("audit"))


@pytest.mark.parametrize(
    "turns,expected,error",
    [
        ([""], None, None),
        (["fictional post"], "fictional post", None),
        (["[图片 #1]纸船[笑]"], "纸船[笑]", None),
        (["[网页图片 #2]"], None, None),
        (["NO_RESPONSE"], None, None),
        (["x" * 31, "NO_REPLY"], None, None),
        (["x" * 31, "[图片 #1：没能加载]纸船"], "纸船", None),
        (["x" * 31, "shortened"], "shortened", None),
        (["x" * 31, "x" * 31], None, "feed_too_long"),
        (["x" * 31, "fictional_internal", "纸船"], "纸船", None),
        (["fictional_internal", "x" * 31, "fictional_internal"], None, "outbound_blocked"),
        (["fictional_internal", "私密的事，不方便在这里说哦。"], None, "outbound_blocked"),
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
    assert "这次最多配 2 张图；画漫画时，页数不要超过这个数。" in rendered
    assert all(s not in rendered for s in ["fictional private detail", "test_reason"])
    record = agent.ledger.get("record", submission.trace_id)
    assert record["conversation_id"] is None and record["scene"] == "public_group"
    assert (record["error"] or {}).get("code") == error
    if not expected and error is None:
        assert record["exec_status"] == "ok"
        assert "feed.declined" in [r["kind"] for r in agent.ledger.rows("audit")]


@pytest.mark.parametrize(
    "word,category",
    [
        ("fictional_internal", "privacy"),
        ("fictional-owner_private", "privacy"),
        ("＠", "privacy"),
        ("工具调用", "style"),
    ],
)
async def test_feed_edits_original_with_matching_hits(setup_agent, word, category):
    original = "纸船 " + word
    agent, channel, model = await setup_agent(stop(original), stop("纸船"))
    await submit(agent)
    await agent.drain()
    _, rewrite = model.requests
    assert text_parts(rewrite.messages[-1].parts) == original
    hits = json.dumps({category: [word]}, ensure_ascii=False)
    assert any(hits in text_parts(m.parts) for m in rewrite.messages if m.role == "system")
    assert channel.posts == [("纸船", [], "public")]


async def test_feed_private_guard_regenerates_from_projected_writing_context(setup_agent):
    private_note = "虚构私密暗号蓝莓钟楼"
    original = private_note + " fictional_internal @fictional-owner_private"
    agent, channel, model = await setup_agent(stop(original), stop("纸船"))
    write(agent, private_note, visibility="private", explicit=True)
    write(agent, "fictional topic paper boat", visibility="public", explicit=True)
    submission = await submit(agent)
    await agent.drain()
    checks = [
        item
        for item in agent.ledger.rows("audit")
        if item["kind"] == "feed.outbound" and item["trace_id"] == submission.trace_id
    ]
    assert set(checks[-1]["initial_outbound_categories"]) == {
        "private_memory",
        "forbidden_name",
        "account",
    }
    assert checks[-1]["outbound_categories"] == [] and private_note not in str(checks)
    _, rewrite = model.requests
    rendered = "\n".join(text_parts(m.parts) for m in rewrite.messages)
    instruction = text_parts(rewrite.messages[-1].parts)
    assert "fictional_internal" in instruction
    assert "fictional-owner_private" not in instruction and "@" not in instruction
    assert all(word not in instruction for word in ("私密", "隐私", "privacy"))
    assert private_note not in rendered
    assert all(
        s in rendered
        for s in [INSTRUCTION, "fictional topic", "fictional topic paper boat", "Fictional persona"]
    )
    assert not rewrite.tools and channel.posts == [("纸船", [], "public")]


async def test_feed_shortens_corrected_original_after_privacy_check(setup_agent):
    original = "fictional_internal" + "纸" * 31
    corrected = "纸船" * 20
    agent, channel, model = await setup_agent(stop(original), stop(corrected), stop("纸船"))
    await submit(agent)
    await agent.drain()
    _, edit, shorten = model.requests
    assert text_parts(edit.messages[-1].parts) == original
    assert text_parts(shorten.messages[-1].parts) == corrected
    assert "缩短" in str(shorten.messages) and original not in str(shorten.messages)
    assert channel.posts == [("纸船", [], "public")]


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


@pytest.mark.parametrize("legacy", [False, True])
async def test_feed_tool_definitions_and_permissions_in_same_group(
    setup_agent, legacy, monkeypatch
):
    agent, channel, model = await setup_agent()
    if legacy:
        manifest = agent.host.manifests["fake-model"]
        data = {**manifest.data, "requires": {"sdk": ">=0.26,<1.0"}}
        monkeypatch.setitem(agent.host.manifests, "fake-model", replace(manifest, data=data))
    for role in ("owner", "member"):
        incoming = event(agent, role=role, scene="public_group", mention=True)
        await agent.receive(incoming)
        await agent.drain()
    owner, member = model.requests
    names = {"core_post_feed", "core_delete_feed"}
    assert names <= {spec.name for spec in owner.tools}
    if legacy:
        assert owner.callable_tools is None and member.callable_tools is None
        assert names.isdisjoint(spec.name for spec in member.tools)
    else:
        assert owner.tools == member.tools
        assert names <= set(owner.callable_tools)
        assert names.isdisjoint(member.callable_tools)
    actor = incoming.message.sender
    specs, _ = await agent.tools(incoming.conversation, actor)
    for name, args in [("core_post_feed", {"text": "纸船"}), ("core_delete_feed", {"number": 1})]:
        result = await agent.execute(
            "test_trace",
            incoming.conversation,
            actor,
            ToolCall(tool=name, arguments=args, call_id=name),
            specs,
            CancelToken(),
        )
        assert (result.status, result.error.code) == ("denied", "permission")
    assert not (channel.posts or channel.deletes)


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
    agent, channel, model = await setup_agent(call, stop("未发布"))
    write(agent, "虚构私密暗号蓝莓钟楼", visibility="private", explicit=True)
    await agent.receive(event(agent))
    await agent.drain()
    assert not channel.posts and len(model.requests) == 2
    error = "invalid_image_number" if bad == "image" else "outbound_blocked"
    assert any(m.role == "tool" and error in str(m) for m in model.requests[-1].messages)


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


@pytest.mark.parametrize("finish_reason", ["error", "deadline"])
async def test_failed_feed_sees_no_chat_history_and_sends_no_fallback(setup_agent, finish_reason):
    agent, channel, model = await setup_agent(
        stop("ordinary reply"), {"finish": finish_reason, "text": "discard"}
    )
    await agent.receive(event(agent, "fictional owner chat marker"))
    await agent.drain()
    chat_count = len(channel.sent)
    submission = await submit(agent)
    await agent.drain()
    assert "fictional owner chat marker" not in str(model.requests[-1].messages)
    assert "ordinary reply" not in str(model.requests[-1].messages)
    assert not channel.posts and len(channel.sent) == chat_count
    assert agent.ledger.feed_result("social-feed", submission.trace_id).status == "failed"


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
            from clytie.backup.asset_references import ledger_references

            assets = agent.host.asset_store.bind(agent.cid, "fake-channel")

            async def post_with_cache(key, text, images, visibility, token):
                assert await assets.read(images[0].asset_id) == expected
                return await feed.post_feed(key, text, images, visibility, token)

            monkeypatch.setattr(channel, "post_feed", post_with_cache)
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
        model.turns.extend(
            [tool("core_post_feed", text="paper[图片 #1]", images=[1]), stop("done")]
        )
        await message(agent, "red" if source == "chat" else None)
        [(body, [image], visibility)] = feed.posts
        import hashlib

        assert image.asset_id == hashlib.sha256(expected).hexdigest()
        assert (body, visibility) == ("paper", "public")
        if source == "web":
            (row,) = [r for r in agent.ledger.rows("intent") if r["kind"] == "feed"]
            assert row["status"] == "sent" and not ledger_references("intent", row)
            with pytest.raises(KeyError):
                await assets.read(image.asset_id)
        if source == "generated":
            assert any(
                "本次生成的图片：#1" in text_parts(m.parts)
                and "编号只用于发动态时选图" in text_parts(m.parts)
                and "图片会自动发出" in text_parts(m.parts)
                for m in model.requests[1].messages
                if m.role == "tool"
            )
    finally:
        await finish(agent)


async def test_feed_capability_origin_assets_events_and_shared_allowance(setup_agent, monkeypatch):
    from clytie.plugin_host.memory import memory_view
    from clytie.sdk.types import ToolResult

    from .test_vision_image import encoded_image

    agent, channel, model = await setup_agent(
        tool("echo", text="paper"), stop("collection"), proactive={"tools": {"echo": {"daily": 1}}}
    )
    capability = agent.host.registrations(agent.cid, "tool")[0].implementation
    for level in ["public", "relationship", "private"]:
        write(agent, "garden blossom " + level, visibility=level, explicit=True)
    projected = memory_view(agent.memory.store, {"memory.read.private"})
    products = [
        await agent.host.asset_store.put(
            agent.cid, encoded_image("PNG", color=color), "image/png", "fixture"
        )
        for color in ["red", "green", "blue"]
    ]
    seen = []

    async def execute(plan, inv, cancel):
        visible = await projected.search("blossom")
        assert [item.content for item in visible] == ["garden blossom public"]
        seen.append(inv)
        return ToolResult(
            call_id="fake-call", status="ok", content="drawn", data={}, assets=products
        )

    monkeypatch.setattr(capability, "execute", execute)
    agent.config["tool_scopes"] = {"echo": {"group": ["owner"], "private": ["owner"]}}
    trace = (await submit(agent, tools=True)).trace_id
    await agent.drain()
    assert len(seen) == 1
    inv = seen[0]
    assert inv.origin == "feed" and inv.actor is None
    assert inv.conversation.model_dump() == dict(
        conversation_id="feed:fake", kind="group", channel_id="fake", scene="public_group"
    )
    assert channel.posts == [("collection", products[:2], "public")]
    assert not channel.reacts and not channel.sent
    events = [e for e in agent.kernel.events if e.name.startswith("task.")]
    assert [e.name for e in events] == ["task.started", "task.completed"]
    assert all(
        e.payload["origin"] == "feed"
        and e.payload["actor_id"] is None
        and e.payload["conversation_id"] == "feed:fake"
        for e in events
    )
    assert agent.ledger.get("record", trace)["conversation_id"] is None
    assert agent.ledger.rows("invocation")[0]["origin"] == "feed"
    assert any(a.get("omitted") == 1 for a in agent.ledger.rows("audit"))
    await agent.submit("owner_private", topic="again", reason="fixture", tools=True)
    await agent.drain()
    assert "proactive_limit" in str(model.requests[-1].messages)
    assert "echo" not in model.requests[-1].callable_tools


async def test_feed_excludes_private_only_tools_and_virtual_group_delivery(setup_agent):
    from clytie.sdk.types import DeliveryIntent

    agent, channel, model = await setup_agent(stop(""), proactive={"tools": {"echo": {"daily": 1}}})
    agent.config["tool_scopes"] = {"echo": {"group": [], "private": ["owner"]}}
    trace = (await submit(agent, tools=True)).trace_id
    await agent.drain()
    assert set(model.requests[0].callable_tools) == {"core_recall"}
    target = "feed:fake"
    agent.admission.mode = "owner_present"
    incoming = event(agent, scene="public_group", cid=target, mention=True)
    assert not await agent.admission.accept_checked(incoming)
    intent = DeliveryIntent(
        trace_id=trace,
        intent_id="d" * 32,
        companion_id=agent.cid,
        channel_id="fake",
        conversation_id=target,
        kind="reply",
        parts=[],
    )
    assert not await agent.admission.allows_delivery_checked(intent, incoming.model_dump())
    assert not agent.admission.observed_groups and not (channel.posts or channel.sent)
    # 即使插件构造了指向该编号的普通交付意图，最终出站也拒绝。
    record = await agent.kernel.open_record(conversation=incoming.conversation)
    intent = intent.model_copy(update={"trace_id": record["trace_id"]})
    await agent.finish(record["trace_id"], "ok", [intent])
    assert agent.ledger.get("intent", intent.intent_id)["error"]["code"] == "not_admitted"
    assert not channel.sent


@pytest.mark.parametrize("group_roles", [["owner"], []])
async def test_feed_service_inherits_virtual_group_and_owner_scope(tmp_path, group_roles):
    from clytie.sdk.types import ToolResult

    from .test_invocation_services import assembled

    agent, channel, caller, provider = await assembled(
        tmp_path, tool("compose_fixture", text="fiction"), stop("")
    )
    feed = FeedChannel(agent.clock)
    agent.kernel.delivery.channels["fake"] = feed
    agent.config["feed"] = agent.kernel.delivery.feed_config = dict(
        account="fake", scene="public_group", visibility="public", max_chars=100
    )
    agent.config["proactive"] = {"tools": {"compose_fixture": {"daily": 1}}}
    agent.config["tool_scopes"] = {"render_fixture": {"group": group_roles, "private": ["owner"]}}
    seen = []
    outcomes = []

    async def render(method, payload, call):
        seen.append(call)
        return {"ok": True}

    async def compose(plan, inv, cancel):
        outcomes.append(await caller.ctx.services.get("fixture.render").call("render", {}))
        return ToolResult(call_id=plan.data["call_id"], status="ok", content="ready", data={})

    caller.run_tool, provider.handle = compose, render
    try:
        await submit(agent, tools=True)
        await agent.drain()
        assert outcomes == ([{"ok": True}] if group_roles else [{"error": "denied"}])
        assert len(seen) == bool(group_roles)
        if seen:
            assert seen[0].actor is None
            assert seen[0].conversation.conversation_id == "feed:fake"
            assert seen[0].conversation.kind == "group"
        assert not (feed.posts or channel.sent or feed.sent)
    finally:
        await finish(agent)


async def test_owner_created_main_story_in_feed_invocation(setup_agent, monkeypatch):
    from clytie.api.operations import plugin_route

    from .host_helpers import enable
    from .test_vision_image import encoded_image

    panel = {"scene": "虚构的纸港", "characters": [], "dialogue": []}
    agent, channel, model = await setup_agent(
        tool(
            "draw_comic",
            title="钟楼",
            pages=[{"panels": [panel]}],
            series={"id": "s1", "arc_end": True, "synopsis": "晨雾散去"},
        ),
        stop("纸船进港"),
        proactive={"tools": {"draw_comic": {"daily": 1}}},
    )
    host = agent.host
    settings = {
        "comic-maker": {},
        "image-gen": {
            "config": {"backends": [{"model": "fictional-image", "api_key_ref": "test_key"}]}
        },
    }
    host.configure(agent.cid, plugins=settings)
    comic = (await enable(host, "comic-maker")).plugin
    agent.config["plugins"].update(dict.fromkeys(settings, {"enabled": True}))
    data = {
        "where": "feed",
        "title": "纸船",
        "premise": "在纸港寻找钟楼",
        "outline": [{"title": "晨雾", "summary": "钟楼只在下雨时出现"}],
    }
    result = await plugin_route(
        host,
        agent.cid,
        host.clock,
        dict(pid="comic-maker", method="POST", subpath="series/create", query={}, json=data),
    )
    assert result["status"] == 200
    prompts = []

    async def render(prompt, images, size, cancel):
        prompts.append(prompt)
        return encoded_image("PNG"), "image/png", {}

    backend = host.runtimes[agent.cid, "image-gen"].plugin.backends[0]
    monkeypatch.setattr(backend, "render", render)
    await submit(agent, tools=True)
    await agent.drain()
    assert "钟楼只在下雨时出现" in str(model.requests[0].messages)
    assert len(prompts) == 1 and "晨雾" in prompts[0] and "钟楼只在下雨时出现" not in prompts[0]
    row = await comic.ctx.storage.get("series.s1")
    assert row["status"] == "finished" and row["origin"]["conversation_id"] == "feed:fake"
    assert row["episodes"][0]["arc"] == 1
    assert len(channel.posts) == 1 and len(channel.posts[0][1]) == 1


async def test_feed_assembles_only_available_tool_sections_in_virtual_conversation(
    setup_agent, monkeypatch
):
    from .host_helpers import enable

    agent, channel, model = await setup_agent(
        stop(""),
        stop(""),
        stop("hello"),
        proactive={"tools": {"draw_comic": {"daily": 2}}},
        context={"material_budget_chars": 800},
    )
    host = agent.host
    settings = {
        "comic-maker": {"config": {"stage": "纸港的钟楼靠风上弦。"}},
        "image-gen": {
            "config": {"backends": [{"model": "fictional-image", "api_key_ref": "test_key"}]}
        },
        "example-behavior": {},
    }
    host.configure(agent.cid, plugins=settings)
    comic = (await enable(host, "comic-maker")).plugin
    await enable(host, "example-behavior")
    agent.config["plugins"].update(dict.fromkeys(settings, {"enabled": True}))

    for series_id, name, cid, kind in [
        ("s1", "动态纸船", "feed:fake", "动态"),
        ("s2", "私聊纸船", "owner_private", "私聊"),
        ("s3", "群聊纸船", "test_group", "群"),
    ]:
        await comic.ctx.storage.set(
            "series." + series_id,
            {
                "id": series_id,
                "title": name,
                "status": "active",
                "origin": {"channel_id": "fake", "conversation_id": cid, "kind": kind},
                "episodes": [{"synopsis": name + "梗概"}],
            },
        )

    invoked = []
    invoke = host.invoke

    async def capture(cid, pid, point, key, *args, **kwargs):
        if point == "context_section":
            invoked.append((pid, args[0]))
        return await invoke(cid, pid, point, key, *args, **kwargs)

    monkeypatch.setattr(host, "invoke", capture)

    await submit(agent, tools=True)
    await agent.drain()
    assert "draw_comic" in model.requests[-1].callable_tools
    messages = [text_parts(m.parts) for m in model.requests[-1].messages]
    sections = [s for s in messages if s.startswith("漫画角色表")]
    assert len(sections) == 1 and "动态纸船梗概" in sections[0]
    assert "舞台：纸港的钟楼靠风上弦。" in sections[0]
    assert all(word not in sections[0] for word in ("私聊纸船", "群聊纸船", "其他地方"))
    assert not any("example_state" in s for s in messages)
    [(plugin_id, request)] = invoked
    assert plugin_id == "comic-maker" and request.actor is None and request.budget_chars == 800
    assert request.scene == "public_group"
    assert request.conversation.model_dump() == {
        "conversation_id": "feed:fake",
        "channel_id": "fake",
        "kind": "group",
        "scene": request.scene,
    }

    invoked.clear()
    agent.config["proactive"]["tools"] = {}
    await submit(agent, tools=True)
    await agent.drain()
    assert "core_recall" in model.requests[-1].callable_tools
    assert "draw_comic" not in model.requests[-1].callable_tools
    assert not invoked and "漫画角色表" not in str(model.requests[-1].messages)
    assert "纸港的钟楼" not in str(model.requests[-1].messages)
    assert not channel.posts
    await agent.receive(event(agent))
    await agent.drain()
    assert {pid for pid, _ in invoked} == {"comic-maker", "example-behavior"}
    rendered = str(model.requests[-1].messages)
    assert "example_state" in rendered and "私聊纸船梗概" in rendered
    assert "舞台：纸港的钟楼靠风上弦。" in rendered


async def test_feed_task_keeps_submission_pending_while_owner_chats(setup_agent, monkeypatch):
    from .test_agent_acceptance import ECHO
    from .test_background_task_slots import hold_capability, settled
    from .test_task_ack import declare_heavy_echo

    agent, channel, _ = await setup_agent(
        ECHO,
        stop("owner reply"),
        stop("post"),
        agent={"max_concurrent_chats": 1},
        proactive={"tools": {"echo": {"daily": 2}}},
    )
    declare_heavy_echo(agent)
    gates, release_all = hold_capability(agent, monkeypatch)
    trace = (await submit(agent, tools=True)).trace_id
    try:
        await settled(agent)
        assert trace in gates
        chat = await agent.receive(event(agent))
        await settled(agent)
        assert [i.trace_id for i in channel.sent] == [chat]
        assert agent.ledger.feed_result("social-feed", trace).status == "pending"
        assert not channel.posts
    finally:
        release_all.set()
        await agent.drain()
    assert agent.ledger.feed_result("social-feed", trace).status == "sent"


async def test_feed_never_offers_watch_video(setup_agent):
    agent, c, model = await setup_agent(stop("虚构动态"), video={"reader": "example-reader"})
    features = c.features().model_copy(update={"supports_video_fetch": True})
    c.features = lambda: features
    agent.host.allows_video = lambda *_: True
    await submit(agent, tools=True)
    await agent.drain()
    assert "core_watch_video" not in {s.name for s in model.requests[-1].tools}
