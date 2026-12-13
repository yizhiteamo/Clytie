import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from clytie.sdk import CancelToken, ChannelUnavailable, CredentialUnavailable, MediaTooLarge
from clytie.sdk.testing import (
    FakeAssetWriter,
    FakeContext,
    FakeIdentity,
    FakeWebSocket,
    FakeWebSocketConnection,
    assert_channel_contract,
)
from clytie.sdk.testing.samples import sample_intent
from clytie.sdk.types import AudioPart, Conversation, ImagePart


def load_channel():
    path = Path(__file__).parents[1]
    spec = importlib.util.spec_from_file_location(
        "qq_channel_test", path / "channel.py", submodule_search_locations=[str(path)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.OneBotChannel


class Credentials:
    def __init__(self, error=None):
        self.error = error

    async def account_secret(self):
        if self.error:
            raise CredentialUnavailable(self.error)
        return "fictional-marker"


class Protocol(FakeWebSocketConnection):
    def __init__(self, *, account="1000000001", reply=None):
        super().__init__()
        self.account, self.reply = account, reply
        self.actions = []

    async def send_text(self, text):
        await super().send_text(text)
        payload = json.loads(text)
        self.actions.append(payload)
        if payload["action"] == "get_login_info":
            result = {"status": "ok", "data": {"user_id": self.account}}
        else:
            result = self.reply
            if callable(result):
                result = result(payload)
            if result is None:
                result = {"status": "ok", "retcode": 0, "data": {"message_id": 7001}}
        if result != "silence":
            self.messages.put_nowait(json.dumps({"echo": payload["echo"], **result}))


def make(tmp_path, protocol=None, **config):
    identity = FakeIdentity(
        "qq-onebot",
        self_account="1000000001",
        conversations={
            ("group", "1000000003"): Conversation(
                conversation_id="test_group",
                kind="group",
                scene="public_group",
                channel_id="qq-onebot",
            )
        },
    )
    ctx = FakeContext(
        plugin_id="qq-onebot",
        root=tmp_path,
        channel=True,
        identity=identity,
        permissions=["network"],
        config={
            "url": "ws://127.0.0.1:1",
            "reconnect_delays": [1],
            "emoji_ids": {"👌": "1", "⏳": "2", "✅": "3", "❌": "4"},
            **config,
        },
    )
    ctx.credentials = Credentials()
    protocol = protocol or Protocol()
    ctx.websocket = FakeWebSocket([protocol])
    return ctx, load_channel()(ctx), protocol


def record():
    return AudioPart(
        raw_ref=json.dumps({"file": "fictional-record", "url": "https://example.invalid/inbound"})
    )


@pytest.mark.parametrize("visibility,right", [("public", 1), ("friends", 4), ("self", 64)])
async def test_feed_posts_with_explicit_visibility_and_deletes_by_receipt(
    tmp_path, visibility, right
):
    ctx, channel, wire = make(
        tmp_path,
        Protocol(reply={"status": "ok", "retcode": 0, "data": {"tid": "post_a"}}),
        media_limits={"image": {"max_bytes": 128, "formats": ["image/png"]}},
    )
    assert channel.features().feed.max_chars == 2000
    assert channel.features().feed.max_images == 9
    images = []
    if visibility != "self":
        images.append(await FakeAssetWriter(ctx.assets).put(b"image", "image/png", "test"))
    await channel.connect()
    try:
        receipt = await channel.post_feed(
            "draft_a", "fictional post", images, visibility, CancelToken()
        )
        assert (receipt.status, receipt.platform_message_id) == ("sent", "post_a")
        assert wire.actions[-1]["action"] == "send_qzone_msg"
        params = wire.actions[-1]["params"]
        assert params["content"] == "fictional post" and params["ugc_right"] == right
        assert params.get("images", []) == (["base64://aW1hZ2U="] if images else [])
        wire.reply = {"status": "ok", "retcode": 0, "data": {}}
        deleted = await channel.delete_feed("delete_a", "post_a", CancelToken())
        assert deleted.status == "sent"
        assert wire.actions[-1]["action"] == "delete_qzone_msg"
        assert wire.actions[-1]["params"] == {"tid": "post_a"}
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "reply,status",
    [
        ({"status": "failed", "retcode": 1400}, "failed"),
        ({"status": "ok", "data": {}}, "unknown"),
        ({"status": "async"}, "unknown"),
        ("silence", "unknown"),
    ],
)
async def test_feed_failure_and_uncertain_result_are_distinct(tmp_path, reply, status):
    ctx, channel, wire = make(tmp_path, Protocol(reply=reply), request_timeout_s=1)
    await channel.connect()
    try:
        task = asyncio.create_task(
            channel.post_feed("draft_a", "fiction", [], "self", CancelToken())
        )
        await ctx.clock.advance_and_drain(0)
        await ctx.clock.advance_and_drain(2)
        assert (await task).status == status
        assert [a["action"] for a in wire.actions].count("send_qzone_msg") == 1
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "enabled,part",
    [
        (False, record()),
        (True, AudioPart(raw_ref="https://example.invalid/legacy")),
    ],
)
async def test_record_disabled_and_legacy_reference_never_open_connection(tmp_path, enabled, part):
    ctx, channel, _ = make(tmp_path, inbound_audio=enabled)
    assert channel.features().supports_audio_fetch is enabled
    with pytest.raises(ValueError, match="^unsupported$"):
        await channel.fetch_media(part, CancelToken(), max_bytes=1024)
    assert not ctx.websocket.opened


async def test_record_short_connection_discards_push_and_preserves_main_connection(tmp_path):
    data = b"\xff\xfb\x90\x00fictional-audio"
    details = {
        "base64": base64.b64encode(data).decode(),
        "file": "fictional-path",
        "url": "https://example.invalid/result",
    }
    extra = Protocol(reply={"status": "ok", "data": details})
    for pushed in [message(), {"post_type": "message", "echo": "get_record"}, "broken", message(2)]:
        extra.messages.put_nowait(json.dumps(pushed))
    ctx, channel, primary = make(tmp_path, inbound_audio=True, max_message_bytes=100_000)
    ctx.websocket.connections.append(extra)
    await channel.connect()
    try:
        before = channel._counts.copy()
        result = await channel.fetch_media(record(), CancelToken(), max_bytes=len(data))
        assert result.data == data and result.media_type == "audio/mpeg"
        assert [(a["action"], a["params"]) for a in extra.actions] == [
            ("get_login_info", {}),
            ("get_record", {"file": "fictional-record", "out_format": "mp3"}),
        ]
        assert extra.closed and not primary.closed and primary.max_message_bytes == 100_000
        assert 4 * ((len(data) + 2) // 3) < extra.max_message_bytes < primary.max_message_bytes
        assert channel._counts == before and channel._queue.empty()
        assert not ctx.http.requests
        for marker in (
            "fictional-record",
            "fictional-path",
            "example.invalid",
            "fictional-audio",
            details["base64"],
        ):
            assert marker not in repr(ctx.log.entries)
    finally:
        await channel.close()


@pytest.mark.parametrize("failure", ["account", "frame", "decoded", "response"])
async def test_record_failure_closes_only_transfer_connection(tmp_path, failure):
    extra = Protocol(
        account="1000000009" if failure == "account" else "1000000001",
        reply={"status": "ok", "data": {"base64": "SUQz" * (3000 if failure == "frame" else 6)}},
    )
    if failure == "response":
        extra.reply = {"status": "failed"}
    ctx, channel, primary = make(tmp_path, inbound_audio=True)
    ctx.websocket.connections.append(extra)
    await channel.connect()
    try:
        error = MediaTooLarge if failure in ("frame", "decoded") else ValueError
        with pytest.raises(error):
            await channel.fetch_media(record(), CancelToken(), max_bytes=16)
        assert extra.closed and not primary.closed and channel.state().status == "online"
        assert [a["action"] for a in extra.actions] == (
            ["get_login_info"] if failure == "account" else ["get_login_info", "get_record"]
        )
    finally:
        await channel.close()


async def test_record_short_connections_share_ten_second_budget_and_cap_at_two(tmp_path):
    ctx, channel, primary = make(tmp_path, inbound_audio=True)
    await channel.connect()

    class SlowHandshake(Protocol):
        async def send_text(self, text):
            if json.loads(text)["action"] == "get_login_info":
                await ctx.clock.sleep(7)
            await super().send_text(text)

    extra = [SlowHandshake(reply="silence") for _ in range(3)]
    ctx.websocket.connections.extend(extra)
    tasks = [
        asyncio.create_task(channel.fetch_media(record(), CancelToken(), max_bytes=24))
        for _ in extra
    ]
    try:
        await ctx.clock.advance_and_drain(7)
        assert ctx.websocket.opened == [primary, *extra[:2]]
        assert all(
            [a["action"] for a in ws.actions] == ["get_login_info", "get_record"]
            for ws in extra[:2]
        )
        await ctx.clock.advance_and_drain(2.99)
        assert not any(task.done() for task in tasks)
        await ctx.clock.advance_and_drain(0.01)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, ValueError) for result in results)
        assert all(ws.closed for ws in ctx.websocket.opened[1:]) and not primary.closed
    finally:
        await channel.close()


def intent(*, react=False):
    sample = sample_intent(react=react)
    return sample.model_copy(
        update={
            "channel_id": "qq-onebot",
            "emoji": "👌" if react else None,
            "target": sample.target.model_copy(
                update={
                    "channel_id": "qq-onebot",
                    "platform_message_id": sample.target.platform_message_id if react else "-7",
                }
            ),
        }
    )


async def test_channel_contract(tmp_path):
    ctx, channel, _ = make(tmp_path)
    await assert_channel_contract(channel, intent(), intent(react=True))
    assert ctx.clock.pending_sleep_count == 0


def test_features_preserve_configured_media_limits(tmp_path):
    _, channel, _ = make(
        tmp_path, media_limits={"image": {"max_bytes": 1024, "formats": ["image/png"]}}
    )
    assert channel.features().media_limits["image"]["max_bytes"] == 1024
    assert channel.features().max_images_per_message == 4


def test_image_count_config_range(tmp_path):
    manifest = json.loads((Path(__file__).parents[1] / "plugin.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(manifest["config"])
    config = {"url": "ws://127.0.0.1:1"}
    assert validator.is_valid(config)
    assert manifest["config"]["properties"]["max_images_per_message"]["default"] == 4
    for limit in (1, 9):
        assert validator.is_valid({**config, "max_images_per_message": limit})
        _, channel, _ = make(tmp_path, max_images_per_message=limit)
        assert channel.features().max_images_per_message == limit
    for invalid in (0, 10, 1.5, True):
        assert not validator.is_valid({**config, "max_images_per_message": invalid})


@pytest.mark.parametrize(
    "image_limit,byte_limit,expected_status,reply",
    [
        (3, 3, "sent", None),
        (3, 3, "unknown", {"status": "async"}),
        (2, 3, "failed", None),
        (3, 2, "failed", None),
    ],
)
async def test_multi_image_send_is_one_ordered_request_or_none(
    tmp_path, image_limit, byte_limit, expected_status, reply
):
    ctx, channel, protocol = make(
        tmp_path,
        Protocol(reply=reply),
        max_images_per_message=image_limit,
        media_limits={"image": {"max_bytes": byte_limit, "formats": ["image/png"]}},
    )
    writer = FakeAssetWriter(ctx.assets)
    parts = [
        ImagePart(asset=await writer.put(page, "image/png", "test")) for page in (b"a", b"b", b"c")
    ]
    message = intent().model_copy(update={"parts": parts, "target": None})
    await channel.connect()
    try:
        receipt = await channel.send(message, CancelToken())
        assert receipt.intent_id == message.intent_id and receipt.status == expected_status
        calls = protocol.actions[1:]
        if expected_status == "failed":
            assert receipt.error.code == "media_limit"
            assert not calls
        else:
            assert [call["action"] for call in calls] == ["send_group_msg"]
            assert calls[0]["params"]["message"] == [
                {"type": "image", "data": {"file": "base64://" + data}}
                for data in ("YQ==", "Yg==", "Yw==")
            ]
    finally:
        await channel.close()


async def test_bound_channel_reference_differs_from_plugin_id(tmp_path):
    ctx, _, protocol = make(tmp_path)
    ctx.identity.channel_id = "example_bot"
    ctx.identity.conversations[("group", "1000000003")] = ctx.identity.conversations[
        ("group", "1000000003")
    ].model_copy(update={"channel_id": "example_bot"})
    channel = load_channel()(ctx)
    sample = intent().model_copy(
        update={
            "channel_id": "example_bot",
            "target": intent().target.model_copy(update={"channel_id": "example_bot"}),
        }
    )
    reaction = intent(react=True).model_copy(
        update={
            "channel_id": "example_bot",
            "target": intent().target.model_copy(update={"channel_id": "example_bot"}),
        }
    )
    await channel.connect()
    try:
        assert (await channel.send(sample, CancelToken())).status == "sent"
        assert (await channel.react(reaction, CancelToken())).status == "sent"
        wrong = reaction.model_copy(
            update={"target": reaction.target.model_copy(update={"conversation_id": "other_group"})}
        )
        assert (await channel.react(wrong, CancelToken())).status == "failed"
        assert len(protocol.actions) == 3
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "reply,status,error",
    [
        ({"status": "ok", "data": {"message_id": 7}}, "sent", None),
        ({"status": "ok", "data": {}}, "unknown", None),
        ({"status": "async", "data": {"message_id": 7}}, "unknown", None),
        ({"status": "failed", "retcode": 1400}, "failed", "permanent"),
        ({"status": "failed", "retcode": 1404}, "failed", "permanent"),
        ({"status": "failed", "retcode": 5001}, "failed", "rate_limited"),
        ({"status": "failed", "retcode": 5002}, "failed", "transient"),
        ({"status": "other", "data": []}, "unknown", None),
        ({"status": "failed"}, "unknown", None),
        ({"status": "failed", "retcode": True}, "unknown", None),
        ({"status": "failed", "retcode": "fictional-secret"}, "unknown", None),
        ({"status": "ok", "data": {"message_id": True}}, "unknown", None),
    ],
)
async def test_receipt_classification(tmp_path, reply, status, error):
    ctx, channel, protocol = make(
        tmp_path,
        Protocol(reply=reply),
        retcode_classes={"5001": "rate_limited", "5002": "transient"},
    )
    await channel.connect()
    try:
        result = await channel.send(intent(), CancelToken())
        assert result.status == status
        assert (result.error.code if result.error else None) == error
        assert protocol.actions[-1]["action"] == "send_group_msg"
        assert protocol.actions[-1]["params"]["group_id"] == "1000000003"
    finally:
        await channel.close()


@pytest.mark.parametrize("react", [False, True])
@pytest.mark.parametrize(
    "mode", ["timeout", "late", "mismatch", "disconnect", "send_error", "cancel"]
)
async def test_pending_unknown_no_resend_or_late_receipt(tmp_path, mode, react):
    ctx, channel, protocol = make(tmp_path, Protocol(reply="silence"), request_timeout_s=2)
    await channel.connect()
    token = CancelToken()
    if mode == "send_error":

        async def fail_after_call(text):
            protocol.actions.append(json.loads(text))
            raise ConnectionError("fictional failure")

        protocol.send_text = fail_after_call
    invoke = channel.react if react else channel.send
    task = asyncio.create_task(invoke(intent(react=react), token))
    await ctx.clock.drain()
    request = protocol.actions[-1]
    try:
        if mode == "disconnect":
            await protocol.close()
        elif mode == "cancel":
            token.cancel()
        else:
            if mode == "mismatch":
                protocol.messages.put_nowait(json.dumps({"echo": "unmatched", "status": "ok"}))
            ctx.clock.advance(2)
        if mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).status == "unknown"
        if not protocol.closed:
            protocol.messages.put_nowait(json.dumps({"echo": request["echo"], "status": "ok"}))
            await ctx.clock.drain()
        assert len(protocol.actions) == 2
        assert not channel._pending
    finally:
        await channel.close()


@pytest.mark.parametrize("cause", ["missing", "mismatch"])
async def test_auth_invalid_never_reconnects(tmp_path, cause):
    ctx, channel, protocol = make(
        tmp_path,
        Protocol(account="1000000002" if cause == "mismatch" else "1000000001"),
        reconnect_delays=[1, 2],
    )
    if cause == "missing":
        ctx.credentials = Credentials("missing")
    with pytest.raises(ChannelUnavailable) as caught:
        await channel.connect()
    assert caught.value.code == "auth_invalid"
    assert channel.state().status == "auth_invalid"
    await ctx.clock.advance_and_drain(100)
    assert len(ctx.websocket.opened) == (1 if cause == "mismatch" else 0)
    await channel.close()
    assert "fictional-marker" not in repr(ctx.log.entries)


@pytest.mark.parametrize(
    "reply,disabled",
    [
        ({"status": "ok"}, False),
        ({"status": "failed", "retcode": 1404}, True),
        ({"status": "failed", "retcode": 5001}, False),
    ],
)
async def test_reaction_compatibility(tmp_path, reply, disabled):
    ctx, channel, protocol = make(tmp_path, Protocol(reply=reply))
    await channel.connect()
    try:
        await channel.react(intent(react=True), CancelToken())
        assert channel.features().react_kinds == ("group",)
        assert channel.features().supports_react is not disabled
        await channel.react(intent(react=True), CancelToken())
        assert len(protocol.actions) == (2 if disabled else 3)
        assert protocol.actions[1]["params"] == {"message_id": "fake-message", "emoji_id": "1"}
        assert channel.state().status == "online"
    finally:
        await channel.close()


async def test_missing_reaction_config_skips_action(tmp_path):
    _, channel, protocol = make(tmp_path, emoji_ids={"👌": "1"})
    await channel.connect()
    try:
        await channel.react(intent(react=True), CancelToken())
        assert not channel.features().supports_react
        assert len(protocol.actions) == 1
    finally:
        await channel.close()


async def test_heartbeat_reconnect_repeats_last_delay_and_recovers(tmp_path):
    ctx, channel, protocol = make(tmp_path, heartbeat_timeout_s=5, reconnect_delays=[1, 2])

    restored = Protocol()

    class FailingSocket:
        def __init__(self):
            self.calls = 0

        async def connect(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return protocol
            if self.calls >= 4:
                return restored
            raise ConnectionError("fictional-secret")

    ctx.websocket = FailingSocket()
    await channel.connect()
    await ctx.clock.advance_and_drain(5)
    assert channel.state().status == "unknown"
    await ctx.clock.advance_and_drain(3)
    assert ctx.websocket.calls == 3
    assert not channel._manager.done()
    await ctx.clock.advance_and_drain(1)
    assert ctx.websocket.calls == 3
    await ctx.clock.advance_and_drain(1)
    assert ctx.websocket.calls == 4
    assert channel.state().status == "online"
    await channel.close()
    await ctx.clock.advance_and_drain(100)
    assert ctx.websocket.calls == 4
    assert ctx.clock.pending_sleep_count == 0
    assert "fictional-secret" not in repr(ctx.log.entries)


async def test_no_outbound_before_login_verification(tmp_path):
    ctx, channel, protocol = make(tmp_path)

    async def hold_login(text):
        await FakeWebSocketConnection.send_text(protocol, text)
        protocol.actions.append(json.loads(text))

    protocol.send_text = hold_login
    opening = asyncio.create_task(channel.connect())
    await ctx.clock.drain()
    try:
        assert channel.state().status == "connecting"
        for receipt in (
            await channel.send(intent(), CancelToken()),
            await channel.react(intent(react=True), CancelToken()),
        ):
            assert receipt.status == "failed" and receipt.error.code == "transient"
        assert len(protocol.actions) == 1
    finally:
        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)
        await channel.close()


def message(message_id=1, **changes):
    return {
        "post_type": "message",
        "message_type": "group",
        "message_id": message_id,
        "self_id": 1000000001,
        "user_id": 1000000004,
        "group_id": 1000000003,
        "time": 946_684_800,
        "message": [{"type": "text", "data": {"text": "fictional-message"}}],
        **changes,
    }


async def test_event_identity_queue_limits_and_status_counters(tmp_path):
    ctx, channel, protocol = make(tmp_path, queue_limit=1)
    await channel.connect()
    try:
        for item in [
            message(self_id=1000000002),
            message(user_id=1000000001),
            message(2),
            message(3),
        ]:
            protocol.messages.put_nowait(json.dumps(item))
        await ctx.clock.drain(128)
        snapshot = ctx.state.snapshot.states[ctx.plugin_id]
        assert snapshot["self_id_mismatch"] == 1
        assert snapshot["queue_overflow"] == 1
        stream = channel.events()
        assert (await anext(stream)).event_id == "qq-onebot:2"
        await stream.aclose()
        assert any(entry[1] == "qq.queue_overflow" for entry in ctx.log.entries)
    finally:
        await channel.close()


@pytest.mark.parametrize("kind", ["group", "private"])
async def test_history_matches_live_event_and_addresses_bound_conversation(tmp_path, kind):
    from datetime import timedelta

    ctx, channel, protocol = make(tmp_path, history=True)
    target = "test_group" if kind == "group" else "owner_private"
    peer = "1000000003" if kind == "group" else "1000000004"
    if kind == "private":
        ctx.identity.conversations[kind, peer] = Conversation(
            conversation_id=target, kind=kind, scene="owner_private", channel_id="qq-onebot"
        )
    raw = message(-7, message_type=kind, time=int(ctx.clock.now().timestamp()))
    historical = dict(raw)
    del historical["self_id"]
    protocol.reply = {"status": "ok", "data": {"messages": [historical]}}
    await channel.connect()
    try:
        protocol.messages.put_nowait(json.dumps(raw))
        live = await anext(channel.events())
        events = await channel.history(
            target,
            after=live.message.sent_at - timedelta(seconds=1),
            limit=50,
            cancel=CancelToken(),
        )
        assert events == [live]
        action = protocol.actions[-1]
        assert action["action"] == f"get_{'group' if kind == 'group' else 'friend'}_msg_history"
        assert action["params"] == {
            "group_id" if kind == "group" else "user_id": peer,
            "message_seq": "0",
            "count": 50,
            "reverse_order": True,
        }
    finally:
        await channel.close()


async def test_history_disabled_and_unsupported_do_not_request_again(tmp_path):
    for enabled in (False, True):
        ctx, channel, protocol = make(tmp_path, history=enabled)
        protocol.reply = {"status": "failed", "retcode": 1404}
        await channel.connect()
        try:
            assert channel.features().supports_history == enabled
            for _ in range(2):
                with pytest.raises(ChannelUnavailable):
                    await channel.history(
                        "test_group", after=ctx.clock.now(), limit=1, cancel=CancelToken()
                    )
            assert not channel.features().supports_history
            assert len(protocol.actions[1:]) == int(enabled)
        finally:
            await channel.close()


@pytest.mark.parametrize("last_page", ["complete", "failed", "cancelled"])
async def test_history_pages_overlap_limit_after_and_partial_cancel(tmp_path, last_page):
    from datetime import timedelta

    ctx, channel, wire = make(tmp_path, history=True, history_page_size=4)
    base = ctx.clock.now()
    stamp = int(base.timestamp())

    def item(n, **changes):
        return message(n, time=stamp + n, **changes)

    def reply(request):
        if request["params"]["message_seq"] == "0":
            return {
                "status": "ok",
                "data": {
                    "messages": [
                        item(3),
                        item(5),
                        item(4, user_id=1000000001),
                        item(6, group_id=1000000008),
                    ]
                },
            }
        assert request["params"]["message_seq"] == "3"
        if last_page == "failed":
            return {"status": "failed", "retcode": 1400}
        return {"status": "ok", "data": {"messages": [item(3), item(1), item(2), "bad"]}}

    wire.reply = reply
    await channel.connect()
    token = CancelToken()
    try:
        job = asyncio.create_task(
            channel.history("test_group", after=base + timedelta(seconds=1), limit=4, cancel=token)
        )
        await ctx.clock.advance_and_drain(0.99)
        assert len(wire.actions) == 2 and not job.done()
        if last_page == "cancelled":
            token.cancel("timeout")
        await ctx.clock.advance_and_drain(0.01)
        events = await job
        expected = [2, 3, 5] if last_page == "complete" else [3, 5]
        assert [e.message.ref.platform_message_id for e in events] == list(map(str, expected))
        assert len(wire.actions) == (2 if last_page == "cancelled" else 3)
        assert all(action["params"]["reverse_order"] is True for action in wire.actions[1:])
        assert ctx.state.snapshot.states[ctx.plugin_id]["malformed"] >= 1
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "reply", [{"status": "failed", "retcode": 1400}, {"status": "ok", "data": {"messages": {}}}]
)
async def test_history_first_page_failure_is_structured(tmp_path, reply):
    ctx, channel, wire = make(tmp_path, history=True)
    wire.reply = reply
    await channel.connect()
    try:
        with pytest.raises(ChannelUnavailable) as exc:
            await channel.history(
                "test_group", after=ctx.clock.now(), limit=50, cancel=CancelToken()
            )
        assert exc.value.code == "history_failed"
        assert channel.features().supports_history
    finally:
        await channel.close()


async def test_history_1404_resets_only_on_verified_reconnect(tmp_path):
    ctx, channel, first = make(tmp_path, history=True)
    first.reply = {"status": "failed", "retcode": 1404}
    second = Protocol(reply={"status": "ok", "data": {"messages": []}})
    ctx.websocket.connections.append(second)
    await channel.connect()
    try:
        with pytest.raises(ChannelUnavailable):
            await channel.history(
                "test_group", after=ctx.clock.now(), limit=2, cancel=CancelToken()
            )
        assert not channel.features().supports_history
        await first.close()
        await ctx.clock.advance_and_drain(1)
        assert channel.features().supports_history
        assert (
            await channel.history(
                "test_group", after=ctx.clock.now(), limit=2, cancel=CancelToken()
            )
            == []
        )
    finally:
        await channel.close()


async def test_reconnect_restores_reactions_and_reads_new_secret(tmp_path):
    first = Protocol(reply={"status": "failed", "retcode": 1404})
    ctx, channel, _ = make(tmp_path, first, reconnect_delays=[1])
    second = Protocol()
    ctx.websocket.connections.append(second)
    await channel.connect()
    try:
        await channel.react(intent(react=True), CancelToken())
        assert not channel.features().supports_react
        await first.close()
        await ctx.clock.advance_and_drain(1)
        assert channel.state().status == "online"
        assert channel.features().supports_react
        assert len(ctx.websocket.opened) == 2
    finally:
        await channel.close()


async def test_close_cancels_pending_connect(tmp_path):
    ctx, channel, _ = make(tmp_path)
    entered, released = asyncio.Event(), asyncio.Event()

    class BlockedSocket:
        async def connect(self, *args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

    ctx.websocket = BlockedSocket()
    opening = asyncio.create_task(channel.connect())
    await entered.wait()
    try:
        await channel.close()
        assert released.is_set()
        assert opening.done()
    finally:
        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)


async def test_close_unblocks_events_without_pending_clock(tmp_path):
    ctx, channel, _ = make(tmp_path)
    await channel.connect()
    stream = channel.events()
    pending = asyncio.create_task(anext(stream))
    await ctx.clock.drain()
    await channel.close()
    with pytest.raises(StopAsyncIteration):
        await pending
    await stream.aclose()
    assert ctx.clock.pending_sleep_count == 0


async def test_only_matching_heartbeat_renews_liveness(tmp_path):
    ctx, channel, protocol = make(tmp_path, heartbeat_timeout_s=5)
    await channel.connect()
    try:
        await ctx.clock.advance_and_drain(4)
        protocol.messages.put_nowait(
            json.dumps(
                {
                    "post_type": "meta_event",
                    "meta_event_type": "heartbeat",
                    "self_id": 1000000001,
                }
            )
        )
        await ctx.clock.drain()
        await ctx.clock.advance_and_drain(4)
        assert channel.state().status == "online"
        protocol.messages.put_nowait(
            json.dumps(
                {
                    "post_type": "meta_event",
                    "meta_event_type": "heartbeat",
                    "self_id": 1000000002,
                }
            )
        )
        await ctx.clock.drain()
        await ctx.clock.advance_and_drain(1)
        assert protocol.closed
        assert channel.state().status == "unknown"
    finally:
        await channel.close()


@pytest.mark.parametrize("react", [False, True])
@pytest.mark.parametrize("state", ["offline", "connecting", "unknown", "auth_invalid"])
async def test_not_online_is_definitely_unsent(tmp_path, react, state):
    _, channel, protocol = make(tmp_path)
    await channel._publish(state)
    invoke = channel.react if react else channel.send
    result = await invoke(intent(react=react), CancelToken())
    assert result.status == "failed" and result.error.code == "transient"
    assert not protocol.sent and not protocol.actions
    await channel.close()


@pytest.mark.parametrize("react", [False, True])
@pytest.mark.parametrize("connection", ["missing", "closed"])
async def test_connection_unavailable_before_send_is_transient(tmp_path, react, connection):
    _, channel, protocol = make(tmp_path)
    await channel._publish("online")
    if connection == "closed":
        await protocol.close()
        channel._ws = protocol
    invoke = channel.react if react else channel.send
    result = await invoke(intent(react=react), CancelToken())
    assert result.status == "failed" and result.error.code == "transient"
    assert not protocol.sent and not protocol.actions
    assert not channel._pending
    await channel.close()


async def test_request_default_timeout_is_thirty_seconds(tmp_path):
    ctx, channel, protocol = make(tmp_path, Protocol(reply="silence"))
    await channel.connect()
    task = asyncio.create_task(channel.send(intent(), CancelToken()))
    try:
        await ctx.clock.drain()
        await ctx.clock.advance_and_drain(29)
        assert not task.done()
        await ctx.clock.advance_and_drain(1)
        assert (await task).status == "unknown"
        assert len(protocol.actions) == 2
    finally:
        await channel.close()


def test_reconnect_and_request_defaults():
    schema = json.loads((Path(__file__).parents[1] / "plugin.json").read_text(encoding="utf-8"))[
        "config"
    ]
    assert schema["properties"]["request_timeout_s"]["default"] == 30
    delays = schema["properties"]["reconnect_delays"]
    assert delays["default"] == [1, 2, 4, 8, 16, 30]
    assert delays["minItems"] == 1


async def test_close_stops_repeated_reconnect_wait(tmp_path):
    ctx, channel, protocol = make(tmp_path, reconnect_delays=[1])

    class FailingSocket:
        calls = 0

        async def connect(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return protocol
            raise ConnectionError("fictional failure")

    ctx.websocket = FailingSocket()
    await channel.connect()
    await protocol.close()
    await ctx.clock.advance_and_drain(3)
    assert ctx.websocket.calls == 4
    assert not channel._manager.done()
    await channel.close()
    await ctx.clock.advance_and_drain(100)
    assert ctx.websocket.calls == 4
    assert ctx.clock.pending_sleep_count == 0


async def test_owner_notice_capture_is_not_an_inbound_event(tmp_path):
    from clytie.sdk.types import Actor

    ctx, channel, protocol = make(tmp_path)
    ctx.identity.actors["1000000002"] = Actor(
        actor_id="owner", role="owner", channel_id="qq-onebot"
    )
    await channel.connect()
    try:
        channel.capture.start()
        protocol.messages.put_nowait(
            json.dumps(
                {
                    "self_id": "1000000001",
                    "post_type": "notice",
                    "notice_type": "group_msg_emoji_like",
                    "user_id": "1000000002",
                    "is_add": True,
                    "likes": [{"emoji_id": "7"}],
                }
            )
        )
        for _ in range(20):
            await ctx.clock.sleep(0)
        assert channel.capture.status()["ids"] == ["7"]
        assert channel._queue.empty()
        assert "1000000002" not in str(ctx.log.entries)
    finally:
        await channel.close()


@pytest.mark.parametrize("remove", [False, True])
async def test_reaction_remove_precedes_add(tmp_path, remove):
    _, channel, protocol = make(tmp_path, react_remove=remove)
    await channel.connect()
    try:
        assert channel.features().supports_react_remove is remove
        receipt = await channel.react(
            intent(react=True).model_copy(update={"replaces_emoji": "⏳"}), CancelToken()
        )
        assert receipt.status == "sent"
        calls = [p for p in protocol.actions if p["action"] == "set_msg_emoji_like"]
        assert len(calls) == (2 if remove else 1)
        if remove:
            assert calls[0]["params"]["set"] is False
            assert calls[0]["params"]["emoji_id"] == "2"
        assert "set" not in calls[-1]["params"]
    finally:
        await channel.close()


@pytest.mark.parametrize("code,remove_enabled", [(1404, False), (5001, True)])
async def test_remove_failure_still_adds_and_only_remove_degrades(tmp_path, code, remove_enabled):
    class RemovalProtocol(Protocol):
        async def send_text(self, text):
            request = json.loads(text)
            self.reply = (
                {"status": "failed", "retcode": code}
                if request["params"].get("set") is False
                else {"status": "ok", "retcode": 0}
            )
            await super().send_text(text)

    ctx, channel, protocol = make(tmp_path, RemovalProtocol(), react_remove=True)
    await channel.connect()
    try:
        target = intent(react=True).model_copy(update={"replaces_emoji": "⏳"})
        assert (await channel.react(target, CancelToken())).status == "sent"
        assert channel.features().supports_react
        assert channel.features().supports_react_remove is remove_enabled
        await channel.react(target, CancelToken())
        removals = [x for x in protocol.actions if x["params"].get("set") is False]
        assert len(removals) == (2 if remove_enabled else 1)
        await channel._disconnect()
        ctx.websocket.connections.append(Protocol())
        await channel._open()
        assert channel.features().supports_react_remove
    finally:
        await channel.close()


async def test_remove_timeout_still_adds_new_marker(tmp_path):
    class SilentRemoval(Protocol):
        async def send_text(self, text):
            data = json.loads(text)
            self.reply = (
                "silence" if data["params"].get("set") is False else {"status": "ok", "retcode": 0}
            )
            await super().send_text(text)

    ctx, channel, protocol = make(tmp_path, SilentRemoval(), react_remove=True)
    await channel.connect()
    try:
        task = asyncio.create_task(
            channel.react(
                intent(react=True).model_copy(update={"replaces_emoji": "⏳"}), CancelToken()
            )
        )
        for _ in range(20):
            await ctx.clock.sleep(0)
        ctx.clock.advance(30)
        for _ in range(30):
            await ctx.clock.sleep(0)
        assert task.done()
        assert (await task).status == "sent"
        assert len([x for x in protocol.actions if x["action"] == "set_msg_emoji_like"]) == 2
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "route", ["capture_start", "capture_status", "capture_cancel", "config_proposal"]
)
async def test_capture_route_without_channel_returns_conflict(route):
    load_channel()
    from qq_channel_test.plugin import Plugin

    assert await getattr(Plugin(), route)({}) == {
        "status": 409,
        "json": {"code": "channel_unavailable"},
    }


async def test_config_proposal_requires_current_complete_capture(tmp_path):
    ctx, channel, _ = make(tmp_path)
    from qq_channel_test.plugin import Plugin

    plugin = Plugin()
    plugin.channel = channel
    session = channel.capture.start()["session"]
    request = {"query": {"session": session}}
    assert (await plugin.config_proposal(request))["json"] == {"code": "capture_incomplete"}
    waiting = asyncio.create_task(
        plugin.capture_status({"query": {"session": session, "wait": "1"}})
    )
    await ctx.clock.drain()
    await plugin.capture_cancel({"json": {"session": session}})
    session = channel.capture.start()["session"]
    ctx.clock.advance(0.25)
    assert (await waiting)["json"] == {"code": "capture_stale"}
    assert (await plugin.config_proposal(request))["json"] == {"code": "capture_stale"}
    request["query"]["session"] = session
    ctx.identity.actors["1000000002"] = ctx.identity.resolve_actor("1000000002").model_copy(
        update={"role": "owner"}
    )
    channel.capture.feed(
        {
            "post_type": "notice",
            "notice_type": "group_msg_emoji_like",
            "user_id": "1000000002",
            "is_add": True,
            "likes": [{"emoji_id": n} for n in range(1, 5)],
        }
    )
    assert await plugin.config_proposal(request) == {
        "status": 200,
        "json": {"changes": {"emoji_ids": {"👌": "1", "⏳": "2", "✅": "3", "❌": "4"}}},
    }
    await plugin.capture_cancel({"json": {"session": session}})
    assert (await plugin.config_proposal(request))["json"] == {"code": "capture_incomplete"}


@pytest.mark.parametrize(
    "reply,expected",
    [
        (
            {
                "status": "ok",
                "retcode": 0,
                "data": {"group_id": "1000000003", "user_id": "1000000002"},
            },
            True,
        ),
        ({"status": "failed", "retcode": 1}, None),
        ({"status": "ok", "retcode": 0, "data": {}}, None),
    ],
)
async def test_membership_query_verifies_response_without_guessing_failure(
    tmp_path, reply, expected
):
    from clytie.sdk.types import Actor

    ctx, channel, protocol = make(tmp_path, Protocol(reply=reply))
    ctx.identity.actors["1000000002"] = Actor(
        actor_id="owner", role="owner", channel_id="qq-onebot"
    )
    await channel.connect()
    try:
        assert channel.features().supports_membership
        assert await channel.is_member("test_group", "owner") is expected
        assert protocol.actions[-1]["action"] == "get_group_member_info"
        assert protocol.actions[-1]["params"] == {
            "group_id": "1000000003",
            "user_id": "1000000002",
            "no_cache": True,
        }
        assert "1000000002" not in repr(ctx.log.entries)
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "notice,kind", [("group_increase", "member_join"), ("group_decrease", "member_leave")]
)
async def test_membership_notice_reaches_core_as_generic_notice(tmp_path, notice, kind):
    ctx, channel, protocol = make(tmp_path)
    await channel.connect()
    try:
        protocol.messages.put_nowait(
            json.dumps(
                {
                    "post_type": "notice",
                    "notice_type": notice,
                    "self_id": "1000000001",
                    "group_id": "1000000003",
                    "user_id": "1000000002",
                }
            )
        )
        stream = channel.events()
        event = await anext(stream)
        assert event.type == "conversation.notice" and event.notice.kind == kind
        assert not event.dedupable and event.message is None
        await stream.aclose()
    finally:
        await channel.close()


async def test_full_notice_queue_does_not_block_membership_reply_or_heartbeat(tmp_path):
    from clytie.sdk.types import Actor

    ctx, channel, protocol = make(
        tmp_path,
        Protocol(
            reply={
                "status": "ok",
                "retcode": 0,
                "data": {"group_id": "1000000003", "user_id": "1000000002"},
            }
        ),
        queue_limit=1,
    )
    ctx.identity.actors["1000000002"] = Actor(
        actor_id="owner", role="owner", channel_id="qq-onebot"
    )
    await channel.connect()
    query = None
    try:
        queued = object()
        channel._queue.put_nowait(queued)
        ctx.clock.advance(1)
        protocol.messages.put_nowait(
            json.dumps(
                {
                    "post_type": "notice",
                    "notice_type": "group_decrease",
                    "self_id": "1000000001",
                    "group_id": "1000000003",
                    "user_id": "1000000002",
                }
            )
        )
        protocol.messages.put_nowait(
            json.dumps(
                {
                    "post_type": "meta_event",
                    "meta_event_type": "heartbeat",
                    "self_id": "1000000001",
                }
            )
        )
        query = asyncio.create_task(channel.is_member("test_group", "owner"))
        for _ in range(100):
            await ctx.clock.advance_and_drain(0)
            if query.done():
                break
        assert query.done(), "full inbound queue blocked the membership reply"
        assert query.result() is True
        assert channel._last_heartbeat == ctx.clock.monotonic()
        assert channel._counts["queue_overflow"] == 1
        assert channel._queue.get_nowait() is queued
        assert channel.state().status == "online"
    finally:
        if query is not None:
            query.cancel()
            await asyncio.gather(query, return_exceptions=True)
        await channel.close()


@pytest.mark.parametrize(
    "change",
    [
        {"channel_id": "other"},
        {"conversation_id": "other"},
        {"platform_message_id": "invalid"},
    ],
)
async def test_invalid_reply_target_stops_before_transport(tmp_path, change):
    _, channel, protocol = make(tmp_path)
    sample = intent()
    await channel.connect()
    try:
        reply = sample.model_copy(update={"target": sample.target.model_copy(update=change)})
        receipt = await channel.send(reply, CancelToken())
        assert receipt.status == "failed" and receipt.error.code == "invalid_request"
        assert [call["action"] for call in protocol.actions] == ["get_login_info"]
    finally:
        await channel.close()


def mention_message(*accounts, **changes):
    return message(
        message=[{"type": "at", "data": {"qq": account}} for account in accounts],
        **changes,
    )


def member_info(*, card="fictional-card", nickname="fictional-nickname", **fields):
    return {
        "status": "ok",
        "retcode": 0,
        "data": {
            "group_id": "1000000003",
            "user_id": "1000000002",
            "card": card,
            "nickname": nickname,
            **fields,
        },
    }


@pytest.mark.parametrize(
    "reply,name",
    [
        (member_info(), "fictional-card"),
        (member_info(card=""), "fictional-nickname"),
        (member_info(card=None, nickname=""), None),
        ({"status": "failed", "retcode": 1400}, None),
        (member_info(user_id="1000000007"), None),
        (member_info(group_id="1000000008"), None),
        (member_info(card=3, nickname=[]), None),
    ],
)
async def test_group_mentions_use_verified_member_info(tmp_path, reply, name):
    ctx, channel, wire = make(tmp_path, Protocol(reply=reply))
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(mention_message(1000000002, 1000000002)))
        event = await anext(channel.events())
        assert [part.display_name for part in event.message.parts] == [name, name]
        assert [a["action"] for a in wire.actions[1:]] == ["get_group_member_info"]
        assert wire.actions[-1]["params"]["user_id"] == "1000000002"
        assert wire.actions[-1]["params"]["group_id"] == "1000000003"
        assert any("get_group_member_info" in repr(entry) for entry in ctx.log.entries)
        assert all(
            value not in repr(ctx.log.entries)
            for value in ("1000000002", "1000000003", "fictional-card", "fictional-nickname")
        )
    finally:
        await channel.close()


async def test_mention_name_allows_cached_info_but_membership_requires_fresh_info(tmp_path):
    from clytie.sdk.types import Actor

    ctx, channel, wire = make(tmp_path, Protocol(reply=member_info()))
    ctx.identity.actors["1000000002"] = Actor(
        actor_id="owner", role="owner", channel_id="qq-onebot"
    )
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(mention_message(1000000002)))
        assert (await anext(channel.events())).message.parts[0].display_name == "fictional-card"
        assert await channel.is_member("test_group", "owner") is True
        assert [a["params"] for a in wire.actions if a["action"] == "get_group_member_info"] == [
            {"group_id": "1000000003", "user_id": "1000000002", "no_cache": allow_fresh_only}
            for allow_fresh_only in (False, True)
        ]
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "kind,account", [("private", 1000000002), ("group", 1000000001), ("group", "all")]
)
async def test_private_self_and_all_mentions_skip_member_lookup(tmp_path, kind, account):
    _, channel, wire = make(tmp_path)
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(mention_message(account, message_type=kind)))
        part = (await anext(channel.events())).message.parts[0]
        assert part.display_name is None
        assert part.everyone is (account == "all")
        assert [a["action"] for a in wire.actions] == ["get_login_info"]
    finally:
        await channel.close()


@pytest.mark.parametrize("notice_type", ["group_increase", "group_decrease"])
async def test_group_mention_cache_is_scoped_expires_and_clears_on_notice(tmp_path, notice_type):
    ctx, channel, wire = make(tmp_path, heartbeat_timeout_s=1000)
    stream = channel.events()

    async def read_name(group=1000000003):
        wire.messages.put_nowait(json.dumps(mention_message(1000000002, group_id=group)))
        return (await anext(stream)).message.parts[0].display_name

    wire.reply = member_info()
    await channel.connect()
    try:
        assert await read_name() == "fictional-card"
        wire.reply = member_info(group_id="1000000008", card="fictional-other-group")
        assert await read_name(1000000008) == "fictional-other-group"
        await ctx.clock.advance_and_drain(599)
        assert await read_name() == "fictional-card"
        assert len(wire.actions) == 3
        await ctx.clock.advance_and_drain(1)
        wire.reply = member_info(card="fictional-expired")
        assert await read_name() == "fictional-expired"
        wire.messages.put_nowait(
            json.dumps(
                dict(
                    post_type="notice",
                    notice_type=notice_type,
                    self_id=1000000001,
                    group_id=1000000003,
                    user_id=1000000002,
                )
            )
        )
        assert (await anext(stream)).type == "conversation.notice"
        wire.reply = member_info(card="fictional-rejoined")
        assert await read_name() == "fictional-rejoined"
        assert len(wire.actions) == 5
    finally:
        await stream.aclose()
        await channel.close()


async def test_three_uncached_mentions_time_out_together_and_deliver_in_order_after_one_second(
    tmp_path,
):
    ctx, channel, wire = make(tmp_path, Protocol(reply="silence"))
    await channel.connect()
    stream = channel.events()
    pending = asyncio.create_task(anext(stream))
    try:
        accounts = [1000000002, 1000000004, 1000000002, 1000000005]
        wire.messages.put_nowait(json.dumps(mention_message(*accounts)))
        wire.messages.put_nowait(json.dumps(message(2)))
        await ctx.clock.advance_and_drain(0.99)
        assert not pending.done()
        await ctx.clock.advance_and_drain(0.01)
        assert pending.done()
        event = pending.result()
        assert [part.display_name for part in event.message.parts] == [None] * len(accounts)
        assert event.message.ref.platform_message_id == "1"
        assert (await anext(stream)).message.ref.platform_message_id == "2"
        assert sorted(a["params"]["user_id"] for a in wire.actions[1:]) == sorted(
            {str(account) for account in accounts}
        )
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()
        await channel.close()


async def test_history_resolves_group_mentions_and_shares_live_cache(tmp_path):
    ctx, channel, wire = make(tmp_path, history=True)
    base = ctx.clock.now()
    raw = mention_message(1000000002, "all", time=int(base.timestamp()) + 1)

    def reply(request):
        if request["action"] == "get_group_msg_history":
            return {"status": "ok", "data": {"messages": [raw]}}
        return member_info()

    wire.reply = reply
    await channel.connect()
    try:
        events = await channel.history("test_group", after=base, limit=5, cancel=CancelToken())
        assert events[0].message.parts[0].display_name == "fictional-card"
        assert events[0].message.parts[1].everyone
        assert events[0].message.parts[1].display_name is None
        wire.messages.put_nowait(json.dumps(raw))
        assert (await anext(channel.events())).message == events[0].message
        assert [a["action"] for a in wire.actions[1:]] == [
            "get_group_msg_history",
            "get_group_member_info",
        ]
    finally:
        await channel.close()


async def test_history_cancellation_during_mention_lookup_preserves_rows(tmp_path):
    ctx, channel, wire = make(tmp_path, history=True)
    base = ctx.clock.now()
    rows = [
        mention_message(1000000002, message_id=i, time=int(base.timestamp()) + i) for i in (1, 2)
    ]
    wire.reply = lambda req: (
        {"status": "ok", "data": {"messages": rows}}
        if req["action"] == "get_group_msg_history"
        else "silence"
    )
    await channel.connect()
    token = CancelToken()
    job = asyncio.create_task(channel.history("test_group", after=base, limit=2, cancel=token))
    try:
        await ctx.clock.drain()
        assert wire.actions[-1]["action"] == "get_group_member_info"
        token.cancel("timeout")
        events = await job
        assert [event.message.ref.platform_message_id for event in events] == ["1", "2"]
        assert all(event.message.parts[0].display_name is None for event in events)
    finally:
        await channel.close()


async def test_queued_mention_skips_lookup_while_connection_is_unverified(tmp_path):
    ctx, channel, wire = make(tmp_path, Protocol(reply=member_info()))
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(mention_message(1000000002)))
        await ctx.clock.drain()
        await channel._publish("connecting")
        event = await anext(channel.events())
        assert event.message.parts[0].display_name is None
        assert [a["action"] for a in wire.actions] == ["get_login_info"]
    finally:
        await channel.close()


def forward(**data):
    return {"type": "forward", "data": data}


def forwarded(*parts):
    return {
        "sender": {"nickname": "fictional-name", "user_id": 1000000008},
        "time": 946_684_801,
        "message": list(parts),
    }


def words(text):
    return {"type": "text", "data": {"text": text}}


async def test_forward_inline_preserves_parts_without_resolving_people_or_logging(tmp_path):
    ctx, channel, wire = make(tmp_path)
    url = "https://example.invalid/share"
    card = {"meta": {"news": {"title": "fictional-title", "jumpUrl": url}}}
    row = forwarded(
        words("fictional-body"),
        {"type": "at", "data": {"qq": "1000000009", "name": "fictional-mention"}},
        {"type": "at", "data": {"qq": "1000000009"}},
        {"type": "at", "data": {"qq": "all"}},
        {"type": "image", "data": {"url": url}},
        {"type": "face", "data": {"id": 1}},
        {"type": "mface", "data": {"summary": "贴纸"}},
        {"type": "record", "data": {"file": "audio"}},
        {"type": "video", "data": {"file": "video"}},
        {"type": "file", "data": {"name": "file"}},
        {"type": "json", "data": {"data": json.dumps(card)}},
    )
    await channel.connect()
    try:
        raw = message(message=[forward(id="ignored", content=[row])])
        wire.messages.put_nowait(json.dumps(raw))
        part = (await anext(channel.events())).message.parts[0]
        assert part.type == "forward" and part.status == "ok" and part.total == 1
        (item,) = part.messages
        assert item.sender_name == "fictional-name" and item.sent_at.timestamp() == row["time"]
        assert [p.type for p in item.parts] == [
            "text",
            "text",
            "text",
            "text",
            "image",
            "sticker",
            "sticker",
            "audio",
            "video",
            "file",
            "card",
            "link",
        ]
        assert item.parts[1].text == "@fictional-mention" and item.parts[2].text == "@某人"
        assert item.parts[3].text == "@全体成员"
        assert item.parts[4].raw_ref == item.parts[-1].url == url
        assert [a["action"] for a in wire.actions] == ["get_login_info"]
        assert (
            "1000000008" not in part.model_dump_json()
            and "1000000009" not in part.model_dump_json()
        )
        assert all(
            s not in repr(ctx.log.entries) for s in ("fictional-", url, "1000000008", "1000000009")
        )
    finally:
        await channel.close()


@pytest.mark.parametrize("standard", [True, False])
async def test_forward_lookup_matches_history_and_live(tmp_path, standard):
    ctx, channel, wire = make(tmp_path, history=True)
    base = ctx.clock.now()
    raw = message(time=int(base.timestamp()) + 1, message=[forward(id="sample")])
    node = {"type": "node", "data": {"nickname": "名" * 65, "content": [words("正文")]}}
    row = forwarded(words("正文"))
    row["sender"]["nickname"] = "名" * 65

    def reply(action):
        if action["action"] == "get_group_msg_history":
            return {"status": "ok", "data": {"messages": [raw, raw]}}
        return {"status": "ok", "data": {"message": [node]} if standard else {"messages": [row]}}

    wire.reply = reply
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(raw))
        live = await anext(channel.events())
        events = await channel.history("test_group", after=base, limit=2, cancel=CancelToken())
        assert len(events) == 1 and events[0].message == live.message
        part = live.message.parts[0]
        assert part.type == "forward" and part.status == "ok"
        assert part.messages[0].sender_name == "名" * 64
        assert part.messages[0].parts[0].text == "正文"
        assert [
            (a["action"], a["params"]) for a in wire.actions if a["action"] == "get_forward_msg"
        ] == [("get_forward_msg", {"id": "sample"}), ("get_forward_msg", {"id": "sample"})]
    finally:
        await channel.close()


@pytest.mark.parametrize(
    "reply",
    [
        {"status": "failed", "retcode": 1404, "wording": "fictional-error"},
        {"status": "ok", "data": {"messages": {}}},
        {"status": "ok", "data": {"messages": [{"message": None}]}},
        {"status": "ok", "data": {"message": [None]}},
    ],
)
async def test_forward_error_delivers_unavailable_once(tmp_path, reply):
    ctx, channel, wire = make(tmp_path, Protocol(reply=reply))
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(message(message=[forward(id="sample"), words("后文")])))
        part, tail = (await anext(channel.events())).message.parts
        assert part.type == "forward" and part.status == "unavailable" and not part.messages
        assert tail.text == "后文" and len(wire.actions) == 2
        assert "fictional-error" not in repr(ctx.log.entries)
    finally:
        await channel.close()


@pytest.mark.parametrize("mode", ["live", "history", "cancel"])
async def test_forwards_share_five_seconds_per_event_and_cancel_cleanly(tmp_path, mode):
    ctx, channel, wire = make(tmp_path, history=True)
    base = ctx.clock.now()
    parts = [forward(id="a"), forward(id="b"), forward(id="c")]
    raw = message(time=int(base.timestamp()) + 1, message=parts)
    wire.reply = lambda req: (
        {"status": "ok", "data": {"messages": [raw]}}
        if req["action"] == "get_group_msg_history"
        else "silence"
    )
    await channel.connect()
    token = CancelToken()
    if mode == "live":
        wire.messages.put_nowait(json.dumps(raw))
        job = asyncio.create_task(anext(channel.events()))
    else:
        job = asyncio.create_task(channel.history("test_group", after=base, limit=1, cancel=token))
    try:
        await ctx.clock.drain(64)
        assert wire.actions[-1]["action"] == "get_forward_msg"
        if mode == "cancel":
            token.cancel()
        else:
            await ctx.clock.advance_and_drain(3)
            wire.messages.put_nowait(
                json.dumps(
                    {
                        "echo": wire.actions[-1]["echo"],
                        "status": "ok",
                        "data": {"messages": [forwarded(words("正文"))]},
                    }
                )
            )
            await ctx.clock.drain(64)
            await ctx.clock.advance_and_drain(1.99)
            assert not job.done()
            await ctx.clock.advance_and_drain(0.01)
        await ctx.clock.drain(64)
        assert job.done() and not channel._pending
        result = await job
        event = result if mode == "live" else result[0]
        assert [part.status for part in event.message.parts] == [
            "unavailable" if mode == "cancel" else "ok",
            "unavailable",
            "unavailable",
        ]
        ids = [a["params"]["id"] for a in wire.actions if a["action"] == "get_forward_msg"]
        assert ids == (["a"] if mode == "cancel" else ["a", "b"])
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await channel.close()


@pytest.mark.parametrize(
    "part,outer,inner",
    [
        (words("字"), 49, 1),
        (words("文" * 1000), 2, 1),
        ({"type": "image", "data": {"file": "fictional-image"}}, 28, 2),
    ],
)
async def test_forward_limits_preserve_outer_prefix_and_each_original_total(
    tmp_path, part, outer, inner
):
    _, channel, wire = make(tmp_path)
    third = forward(content=[forwarded(words("第三层"))])
    nested = forward(content=[forwarded(part, third)] + [forwarded(part)] * 4)
    rows = [forwarded(part, nested)] + [forwarded(part)] * (outer - 1)
    raw = message(message=[forward(content=rows), forward(content=[forwarded(part)] * 51)])
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(raw))
        first, another = (await anext(channel.events())).message.parts
        assert first.type == "forward" and first.total == len(first.messages) == outer
        child = first.messages[0].parts[1]
        assert child.total == 5 and len(child.messages) == inner
        leaf = child.messages[0].parts[1]
        assert leaf.status == "ok" and leaf.total == 1 and not leaf.messages
        assert another.total == 51 and len(another.messages) == outer + inner
        assert len(wire.actions) == 1
    finally:
        await channel.close()


@pytest.mark.parametrize("over", [0, 1])
async def test_forward_mixed_text_budget_drops_whole_rows_and_never_fetches_third_level(
    tmp_path, over
):
    _, channel, wire = make(tmp_path)
    url = "https://example.invalid/post"
    card = {"meta": {"news": {"title": "题", "desc": "文", "jumpUrl": url}}}
    nested = forwarded(
        {"type": "at", "data": {"name": "名", "qq": "1000000009"}},
        {"type": "mface", "data": {"summary": "贴纸"}},
        {"type": "json", "data": {"data": json.dumps(card)}},
        forward(id="third"),
    )
    rows = [
        forwarded(words("字" * (3000 - len("@名贴纸题文" + url) + over))),
        forwarded(forward(id="second")),
    ]
    wire.reply = {"status": "ok", "data": {"messages": [nested, forwarded(words("后文"))]}}
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(message(message=[forward(content=rows)])))
        root = (await anext(channel.events())).message.parts[0]
        assert root.type == "forward" and root.total == len(root.messages) == 2
        child = root.messages[1].parts[0]
        assert child.total == 2 and len(child.messages) == 1 - over
        if not over:
            leaf = child.messages[0].parts[-1]
            assert leaf.status == "ok" and leaf.total is None and not leaf.messages
        assert [a["params"] for a in wire.actions[1:]] == [{"id": "second"}]
    finally:
        await channel.close()


async def test_bad_nested_forward_does_not_spend_sibling_budget(tmp_path):
    _, channel, wire = make(tmp_path)
    bad = forward(content=[forwarded(words("字" * 3000)), None])
    good = forward(content=[forwarded(words("可见"))])
    await channel.connect()
    try:
        raw = message(message=[forward(content=[forwarded(bad, good)])])
        wire.messages.put_nowait(json.dumps(raw))
        root = (await anext(channel.events())).message.parts[0]
        broken, kept = root.messages[0].parts
        assert broken.status == "unavailable" and not broken.messages
        assert kept.messages[0].parts[0].text == "可见"
    finally:
        await channel.close()


@pytest.mark.parametrize("prefix", ["", "@"])
async def test_forward_account_as_display_name_is_never_exposed(tmp_path, prefix):
    ctx, channel, wire = make(tmp_path)
    account = "1000000008"
    row = forwarded({"type": "at", "data": {"qq": int(account), "name": prefix + account}})
    row["sender"]["nickname"] = prefix + account
    await channel.connect()
    try:
        wire.messages.put_nowait(json.dumps(message(message=[forward(content=[row])])))
        part = (await anext(channel.events())).message.parts[0]
        assert part.messages[0].sender_name is None
        assert part.messages[0].parts[0].text == "@某人"
        assert account not in part.model_dump_json() and account not in repr(ctx.log.entries)
    finally:
        await channel.close()


async def test_forward_deadline_includes_blocked_write(tmp_path):
    ctx, channel, wire = make(tmp_path)
    await channel.connect()

    async def slow_write(text):
        wire.actions.append(json.loads(text))
        await ctx.clock.sleep(20)

    wire.send_text = slow_write
    wire.messages.put_nowait(json.dumps(message(message=[forward(id="sample")])))
    stream = channel.events()
    task = asyncio.create_task(anext(stream))
    try:
        await ctx.clock.drain()
        await ctx.clock.advance_and_drain(5)
        assert task.done() and not channel._pending
        assert task.result().message.parts[0].status == "unavailable"
        assert [a["action"] for a in wire.actions] == ["get_login_info", "get_forward_msg"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await stream.aclose()
        await channel.close()
    assert ctx.clock.pending_sleep_count == 0


@pytest.mark.parametrize(
    "mode",
    [
        "disabled",
        "direct",
        "base64",
        "url",
        "path",
        "host",
        "redirect",
        "expired",
        "decoded",
        "frame",
        "account",
        "http_large",
    ],
)
async def test_video_fetch(tmp_path, mode):
    from unittest.mock import AsyncMock

    from clytie.sdk.types import HttpResponse, VideoPart

    url = "https://fictional.invalid/v"
    data = {"base64": base64.b64encode(b"clip").decode()}
    if mode == "url":
        data = {"url": url}
    if mode == "host":
        data = {"url": "https://disallowed.invalid/v"}
    if mode == "path":
        data = {"file": "fictional-path"}
    if mode in {"decoded", "frame"}:
        data = {"base64": "YWFh" * (2 if mode == "decoded" else 300_000)}
    ws = Protocol(
        account="1000000009" if mode == "account" else "1000000001",
        reply={"status": "ok", "data": data},
    )
    ctx, c, _ = make(
        tmp_path,
        inbound_video=mode != "disabled",
        inbound_media={"allowed_hosts": ["fictional.invalid"]},
    )
    ctx.websocket.connections.clear()
    ctx.websocket.connections.append(ws)
    ctx.http.request = AsyncMock(
        return_value=HttpResponse(
            status={"redirect": 302, "expired": 403}.get(mode, 200),
            body=b"clip" if mode != "http_large" else b"large",
            headers={},
        )
    )
    direct = mode in {"direct", "redirect", "expired", "http_large"}
    part = VideoPart(raw_ref=url if direct else "fictional-id")
    assert c.features().supports_video_fetch == (mode != "disabled")
    read = c.fetch_media(part, CancelToken(), max_bytes=4)
    if mode in {"direct", "url", "base64"}:
        assert (await read).data == b"clip"
    elif mode in {"decoded", "frame", "http_large"}:
        with pytest.raises(MediaTooLarge):
            await read
    else:
        with pytest.raises(ValueError, match="^unsupported$" if mode == "disabled" else "^failed$"):
            await read
    if direct or mode == "disabled":
        assert not ctx.websocket.opened
    else:
        assert ws.closed and ws.max_message_bytes == 1024**2 + 8
        assert [a["action"] for a in ws.actions] == (
            ["get_login_info"] if mode == "account" else ["get_login_info", "get_file"]
        )
        if mode != "account":
            assert ws.actions[-1]["params"] == {"file_id": "fictional-id"}
    if direct or mode == "url":
        ctx.http.request.assert_awaited_once_with(
            "GET", url, timeout_s=15, follow_redirects=False, max_bytes=4
        )
    else:
        ctx.http.request.assert_not_awaited()
