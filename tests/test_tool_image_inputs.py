"""用脚本模型、假平台和临时插件验证聊天图片的调用边界。"""

import asyncio
import hashlib
import json
import threading
from io import BytesIO

import pytest
from PIL import Image

from clytie.agent import vision
from clytie.agent.image_context import ImageContext, Slot
from clytie.agent.image_inputs import InvalidImageInput, resolve_image_inputs
from clytie.assets.store import AssetStore
from clytie.backup.coordination import run_sync
from clytie.sdk import CancelToken
from clytie.sdk.testing.samples import sample_event
from clytie.sdk.types import AssetRef, Denial, ImagePart, MediaContent, ModelTurn, ToolResult

from .host_helpers import ROOT, plugin
from .test_agent import event, finish, make_agent
from .test_agent_placeholders import with_parts
from .test_invocation_services import SOURCE_WITH_TOOL
from .test_storage_agent import storage  # noqa: F401
from .test_vision_image import encoded_image


def tool_turn(numbers=None, *, call_id="select"):
    arguments = {"text": "fictional"}
    if numbers is not None:
        arguments["images"] = numbers
    return {
        "finish": "tool_calls",
        "tool_calls": [{"tool": "select_picture", "call_id": call_id, "arguments": arguments}],
    }


def picture_plugins(path, *, approved=True, parameters=None):
    declaration = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_text("utf-8"))[
        "contributes"
    ]["tools"][0]
    if parameters is not None:
        declaration["parameters"] = parameters
    plugin(
        path,
        "picture-service",
        SOURCE_WITH_TOOL,
        contributes={
            "services": [
                {
                    "name": "fixture.picture",
                    "methods": ["read"],
                    "version": "1.0",
                    "context": True,
                    "handler": "service",
                }
            ]
        },
    )
    plugin(
        path,
        "picture-tool",
        SOURCE_WITH_TOOL,
        requires={"sdk": ">=0.29,<1.0"},
        permissions=["media.inbound.read", "assets.write"],
        dependencies={"picture-service": {"version": ">=1"}},
        contributes={
            "tools": [
                dict(
                    declaration,
                    name="select_picture",
                    factory="tool",
                    heavy=True,
                    image_input={"max": 4},
                )
            ]
        },
    )
    return {
        "picture-tool": {
            "enabled": True,
            "approved_permissions": ["media.inbound.read"] if approved else [],
        },
        "picture-service": {"enabled": True},
    }


async def assembled(path, *, approved=True, parameters=None):
    settings = picture_plugins(path, approved=approved, parameters=parameters)
    agent, channel, model = await make_agent(
        path,
        changes={
            "plugins": settings,
            "permissions": {"owner": ["*"], "member": ["select_picture"]},
        },
    )
    host = agent.host
    host.configure(agent.cid, plugins=settings)
    plan = host.plan_start(agent.cid, "picture-tool")
    assert plan.ok and not (await host.apply(plan.plan_id))["failed"]
    agent.features = agent.features.model_copy(update={"supports_images": True})
    features = channel.features().model_copy(update={"supports_media_fetch": True})
    channel.features = lambda: features

    async def fetch(part, cancel):
        if part.raw_ref == "unavailable":
            raise FileNotFoundError
        if part.raw_ref == "animation":
            return MediaContent(data=encoded_image("GIF", animated=True), media_type="image/gif")
        return MediaContent(data=encoded_image("PNG", color=part.raw_ref), media_type="image/png")

    channel.fetch_media = fetch
    return (
        agent,
        model,
        host.runtimes[agent.cid, "picture-tool"].plugin,
        host.runtimes[agent.cid, "picture-service"].plugin,
    )


async def message(agent, color=None, **kwargs):
    incoming = event(agent, **kwargs)
    if color:
        incoming = with_parts(incoming, [*incoming.message.parts, ImagePart(raw_ref=color)])
    trace = await agent.receive(incoming)
    await agent.drain()
    agent.clock.advance(1)
    return trace, incoming.message.ref


def picture_spec(request):
    return next(tool for tool in request.tools if tool.name == "select_picture")


async def send_tool_picture(agent, model, caller, fmt, *, animated=False):
    """Create a real outgoing ledger entry and fake platform receipt, after inbound picture #1."""
    data = encoded_image(fmt, animated=animated)
    media = "image/" + fmt.lower()
    channel = agent.kernel.delivery.channels["fake"]
    features = channel.features().model_copy(
        update={"media_limits": {"image": {"max_bytes": 1024, "formats": [media]}}}
    )
    channel.features = lambda: features

    async def produce(plan, inv, cancel):
        ref = await caller.ctx.asset_writer.put(data, media, "tool")
        return ToolResult(
            call_id=plan.data["call_id"], status="ok", content="", data={}, assets=[ref]
        )

    caller.run_tool = produce
    model.turns.extend([tool_turn(call_id="produce"), {"finish": "stop", "text": ""}])
    await message(agent, "green", scene="public_group", mention=True)
    assert any(
        p.type == "image" and p.asset.asset_id == hashlib.sha256(data).hexdigest()
        for sent in channel.sent
        for p in sent.parts
    )
    return data


@pytest.mark.parametrize("fmt", ["GIF", "WEBP"])
@pytest.mark.parametrize("animated", [False, True], ids=["single-frame", "multi-frame"])
async def test_selection_of_sent_images_keeps_static_bytes_and_rejects_animation_before_prepare(
    tmp_path, monkeypatch, fmt, animated
):
    agent, model, caller, _ = await assembled(tmp_path)
    prepared, encoded = [], []
    original_prepare = caller.prepare
    original_save = Image.Image.save

    def observe_encode(*args, **kwargs):
        encoded.append(True)
        return original_save(*args, **kwargs)

    async def prepare(call, inv):
        prepared.append(await caller.ctx.assets.read(inv.images[0].asset_id))
        return await original_prepare(call, inv)

    async def execute(plan, inv, cancel):
        return ToolResult(call_id=plan.data["call_id"], status="ok", content="ready", data={})

    try:
        data = await send_tool_picture(agent, model, caller, fmt, animated=animated)
        caller.prepare, caller.run_tool = prepare, execute
        monkeypatch.setattr(Image.Image, "save", observe_encode)
        model.turns.append(tool_turn([2]))
        trace, _ = await message(agent, scene="public_group", mention=True)
        assert not encoded
        (result,) = [m.parts[0].text for m in model.requests[-1].messages if m.role == "tool"]
        if animated:
            assert result == "图片 #2 没能加载" and not prepared
            assert not any(r["trace_id"] == trace for r in agent.ledger.rows("invocation"))
        else:
            assert result == "ready" and prepared == [data]
    finally:
        await finish(agent)


async def test_sent_image_pixel_limit_precedes_decode_and_prepare(tmp_path, monkeypatch):
    agent, model, caller, _ = await assembled(tmp_path)
    loaded, prepared = [], []
    original_prepare = caller.prepare

    async def prepare(call, inv):
        prepared.append(inv.images)
        return await original_prepare(call, inv)

    try:
        data = await send_tool_picture(agent, model, caller, "PNG")
        with Image.open(BytesIO(data)) as image:
            decoder = type(image)
            assert image.size == (2, 2)
        original_load = decoder.load

        def observe_decode(*args, **kwargs):
            loaded.append(True)
            return original_load(*args, **kwargs)

        monkeypatch.setattr(vision, "MAX_IMAGE_PIXELS", 3)
        monkeypatch.setattr(decoder, "load", observe_decode)
        caller.prepare = prepare
        model.turns.append(tool_turn([2]))
        await message(agent, scene="public_group", mention=True)
        (error,) = [m.parts[0].text for m in model.requests[-1].messages if m.role == "tool"]
        assert error == "图片 #2 没能加载" and not loaded and not prepared
    finally:
        await finish(agent)


@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_sent_image_check_stops_waiting_but_keeps_worker_slot_until_exit(
    tmp_path, monkeypatch, interrupt
):
    agent, model, caller, _ = await assembled(tmp_path)
    loop = asyncio.get_running_loop()
    entered, returned, release = asyncio.Event(), asyncio.Event(), threading.Event()
    prepared, results = [], []
    original_prepare, execute = caller.prepare, agent.execute

    async def prepare(call, inv):
        prepared.append(inv.images)
        return await original_prepare(call, inv)

    async def observe(*args, **kwargs):
        try:
            result = await execute(*args, **kwargs)
            results.append(result)
            return result
        finally:
            returned.set()

    try:
        await send_tool_picture(agent, model, caller, "PNG")
        store = agent.host.asset_store
        actual_read = store.read_resolved

        def slow_read(resolved):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(20)
            return actual_read(resolved)

        monkeypatch.setattr(store, "read_resolved", slow_read)
        caller.prepare, agent.execute = prepare, observe
        model.turns.append(tool_turn([2]))
        # Hold the other decoder permit so early release of this worker's slot is observable.
        async with agent.image_fetcher.slots:
            trace = await agent.receive(event(agent, scene="public_group", mention=True))
            await asyncio.wait_for(entered.wait(), 10)  # noqa: TID251
            if interrupt == "timeout":
                await agent.clock.advance_and_drain(14)
                assert not returned.is_set()
                await agent.clock.advance_and_drain(1)
            else:
                agent.kernel.tokens[trace].cancel("fixture_cancelled")
            await asyncio.wait_for(returned.wait(), 10)  # noqa: TID251
            assert not prepared and agent.image_fetcher.slots.locked()
            assert not any(r["trace_id"] == trace for r in agent.ledger.rows("invocation"))
            if interrupt == "timeout":
                assert len(results) == 1 and results[0].error.code == "invalid_request"
                assert results[0].content == "图片 #2 没能加载"
            else:
                assert not results
    finally:
        release.set()
        await finish(agent)


async def test_images_from_current_quote_history_and_own_reply_use_ordered_scoped_grants(tmp_path):
    agent, model, caller, provider = await assembled(tmp_path)
    observed = {}
    select = [4, 2, 1, 3]
    original_prepare = caller.prepare

    async def prepare(call, inv):
        if inv.images:
            assert list(call.arguments["images"]) == select
            observed["refs"] = inv.images
            observed["before"] = [await caller.ctx.assets.read(ref.asset_id) for ref in inv.images]
            assert [await caller.ctx.assets.info(ref.asset_id) for ref in inv.images] == list(
                inv.images
            )
        return await original_prepare(call, inv)

    async def handle(method, args, call):
        ref = AssetRef.model_validate(args["source"])
        observed["service"] = ref
        assert await provider.ctx.assets.info(ref.asset_id) == ref
        assert await provider.ctx.assets.read(ref.asset_id) == observed["before"][0]
        with pytest.raises(PermissionError):
            await provider.ctx.assets.path(ref.asset_id)
        return {"ok": True}

    async def execute(plan, inv, cancel):
        if not inv.images:
            product = await caller.ctx.asset_writer.put(
                encoded_image("PNG", color="yellow"), "image/png", "tool"
            )
            return ToolResult(
                call_id=plan.data["call_id"], status="ok", content="", data={}, assets=[product]
            )
        assert inv.images == observed["refs"]
        assert inv.actor.actor_id == "member_b" and inv.task_id
        observed["after"] = [await caller.ctx.assets.read(ref.asset_id) for ref in inv.images]
        service = caller.ctx.services.get("fixture.picture")
        assert await service.call("read", {"source": inv.images[0].model_dump()}) == {"ok": True}
        with pytest.raises(KeyError):
            await provider.ctx.assets.read(observed["service"].asset_id)
        return ToolResult(call_id=plan.data["call_id"], status="ok", content="ready", data={})

    caller.prepare, caller.run_tool, provider.handle = prepare, execute, handle
    group = {"scene": "public_group", "role": "member", "mention": True}
    try:
        _, quote = await message(agent, "blue", actor="member_a", **group)
        for _ in range(4):
            await message(agent, actor="member_a", **group)
        model.turns.extend([tool_turn(call_id="produce"), {"finish": "stop", "text": ""}])
        await message(agent, "green", actor="member_a", **group)
        # Keep the green message and the outgoing image in history; blue now only occurs in the quote.
        agent.config["context"] = {"max_messages": 8}
        model.turns.append(tool_turn(select))
        trace, _ = await message(agent, "animation", actor="member_b", reply_to=quote, **group)
        requests = model.requests[-2:]
        assert (
            picture_spec(requests[0]).model_dump_json()
            == picture_spec(requests[1]).model_dump_json()
        )
        prop = picture_spec(requests[0]).parameters["properties"]["images"]
        assert prop["maxItems"] == 4 and prop["minItems"] == 1 and prop["uniqueItems"]
        assert (
            prop["items"] == {"type": "integer"}
            and "images" not in picture_spec(requests[0]).parameters["required"]
        )
        assert "before" in observed and observed["before"] == observed["after"], [
            (m.role, [part.text for part in m.parts if part.type == "text"])
            for m in requests[1].messages
            if m.role != "system"
        ]
        colors = []
        for data in observed["after"]:
            with Image.open(BytesIO(data)) as picture:
                assert picture.format == "PNG"
                colors.append(picture.convert("RGB").getpixel((0, 0)))
        # The original prefix orders history, then current message and its quote.
        assert colors == [(0, 0, 255), (255, 255, 0), (0, 128, 0), (255, 0, 0)]
        refs = observed["refs"]
        assert observed["service"].asset_id != refs[0].asset_id
        assert all(
            ref.asset_id != hashlib.sha256(data).hexdigest()
            for ref, data in zip(refs, observed["after"])
        )
        for ref in refs:
            with pytest.raises(KeyError):
                await caller.ctx.assets.read(ref.asset_id)
        audit = [r for r in agent.ledger.rows("audit") if r["kind"] == "tool.image_input"]
        assert len(audit) == 1 and audit[0]["trace_id"] == trace
        assert audit[0]["count"] == 4 and audit[0]["numbers"] == select
        (row,) = [r for r in agent.ledger.rows("invocation") if r["trace_id"] == trace]
        assert row["args"]["images"] == select and not row["asset_ids"]
        persisted = json.dumps([audit, row])
        assert all(
            ref.asset_id not in persisted and hashlib.sha256(data).hexdigest() not in persisted
            for ref, data in zip(refs, observed["after"])
        )
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "case", ["unknown", "failed", "expired", "private", "no_vision", "scope", "protection"]
)
async def test_invalid_or_disallowed_inputs_never_reach_prepare(tmp_path, case):
    agent, model, caller, _ = await assembled(tmp_path)
    seen = []
    original = caller.prepare
    results = []
    execute = agent.execute

    async def observe(*args, **kwargs):
        result = await execute(*args, **kwargs)
        results.append(result)
        return result

    agent.execute = observe

    async def prepare(call, inv):
        seen.append(inv)
        return await original(call, inv)

    async def select(req, cancel):
        if case == "expired":
            agent.ledger.expire_content(0)
        return ModelTurn(usage={}, **tool_turn([8] if case == "unknown" else [1]))

    caller.prepare = prepare
    kwargs = {}
    color = "unavailable" if case == "failed" else "blue"
    try:
        if case == "private":
            _, private_ref = await message(agent, "red")
            kwargs.update(scene="public_group", mention=True, reply_to=private_ref)
            color = None
        if case == "no_vision":
            agent.features = agent.features.model_copy(update={"supports_images": False})
        if case in {"scope", "protection"}:
            kwargs.update(scene="public_group", role="member", mention=True)
            if case == "scope":
                agent.config["tool_scopes"] = {"select_picture": {"group": ["owner"]}}
            else:
                agent.protection.active = True
        model.turns.append(select)
        await message(agent, color, **kwargs)
        (error,) = [m.parts[0].text for m in model.requests[-1].messages if m.role == "tool"]
        expected = {
            "unknown": "没有图片 #8",
            "failed": "图片 #1 没能加载",
            "expired": "图片 #1 没能加载",
            "private": "没有图片 #1",
            "no_vision": "没有图片 #1",
            "scope": "权限",
            "protection": "额度",
        }
        assert expected[case] in error
        assert not seen and not agent.ledger.rows("invocation")
        if case not in {"scope", "protection"}:
            assert results[0].error.code == "invalid_request"
    finally:
        await finish(agent)


async def test_unapproved_tool_works_without_images_and_schema_is_stable(tmp_path):
    agent, model, caller, _ = await assembled(tmp_path, approved=False)
    received = []

    async def execute(plan, inv, cancel):
        received.append(inv.images)
        return ToolResult(call_id=plan.data["call_id"], status="ok", content="ok", data={})

    caller.run_tool = execute
    try:
        model.turns.extend([tool_turn(), tool_turn([1]), {"finish": "stop", "text": "done"}])
        await message(agent, "red")
        specs = [picture_spec(req) for req in model.requests]
        assert len(specs) == 3 and len({spec.model_dump_json() for spec in specs}) == 1
        assert "images" not in specs[0].parameters["properties"]
        assert received == [()]
        assert any(
            m.role == "tool" and "invalid_arguments" in m.parts[0].text
            for m in model.requests[-1].messages
        )
    finally:
        await finish(agent)


async def test_prepare_denial_revokes_inherited_image_grant(tmp_path):
    agent, model, caller, _ = await assembled(tmp_path)
    after = asyncio.Event()
    workers = []

    async def prepare(call, inv):
        (ref,) = inv.images
        assert await caller.ctx.assets.info(ref.asset_id) == ref

        async def late():
            await after.wait()
            with pytest.raises((KeyError, PermissionError)):
                await caller.ctx.assets.info(ref.asset_id)

        workers.append(asyncio.create_task(late()))
        return Denial(reason_code="invalid_request", message_for_model="fictional denial")

    caller.prepare = prepare
    try:
        model.turns.append(tool_turn([1]))
        await message(agent, "red")
        after.set()
        assert len(workers) == 1 and not agent.ledger.rows("invocation")
        await asyncio.gather(*workers)
    finally:
        after.set()
        await finish(agent)


async def test_repeated_selection_uses_fresh_alias_and_cancellation_revokes_it(tmp_path):
    agent, model, caller, _ = await assembled(tmp_path)
    refs = []

    async def execute(plan, inv, cancel):
        (ref,) = inv.images
        assert await caller.ctx.assets.read(ref.asset_id) == encoded_image("PNG", color="red")
        refs.append(ref)
        if len(refs) == 2:
            with pytest.raises(KeyError):
                await caller.ctx.assets.read(refs[0].asset_id)
            cancel.cancel("fixture_cancelled")
            with pytest.raises(asyncio.CancelledError):
                await caller.ctx.assets.info(ref.asset_id)
            return ToolResult(call_id=plan.data["call_id"], status="cancelled", content="", data={})
        return ToolResult(call_id=plan.data["call_id"], status="ok", content="", data={})

    caller.run_tool = execute
    try:
        model.turns.extend([tool_turn([1]), tool_turn([1], call_id="again")])
        await message(agent, "red")
        assert len(refs) == 2 and refs[0].asset_id != refs[1].asset_id
        assert [r["status"] for r in agent.ledger.rows("invocation")] == ["ok", "cancelled"]
        with pytest.raises(KeyError):
            await caller.ctx.assets.read(refs[1].asset_id)
    finally:
        await finish(agent)


async def test_schema_composition_allows_host_images_and_preserves_nested_constraints(tmp_path):
    shared = {
        "type": "object",
        "properties": {"text": {"type": "string"}, "nested": {"$ref": "#/$defs/shared"}},
        "additionalProperties": False,
    }
    parameters = {
        "type": "object",
        "$defs": {"shared": shared},
        "allOf": [{"oneOf": [{"anyOf": [{"$ref": "#/$defs/shared"}]}]}],
    }
    agent, model, caller, _ = await assembled(tmp_path, parameters=parameters)
    received = []

    async def execute(plan, inv, cancel):
        received.append(inv.images)
        return ToolResult(call_id=plan.data["call_id"], status="ok", content="ok", data={})

    caller.run_tool = execute
    try:
        for index, numbers in enumerate(([1], [1], None)):
            turn = tool_turn(numbers, call_id=f"composition-{index}")
            if index:
                turn["tool_calls"][0]["arguments"]["nested"] = {"images": [1]}
            model.turns.extend([turn, {"finish": "stop", "text": "done"}])
            await message(agent, "blue")
            (result,) = [m.parts[0].text for m in model.requests[-1].messages if m.role == "tool"]
            assert result == ("invalid_arguments" if index else "ok")
        assert len(received) == 1
    finally:
        await finish(agent)


async def test_expired_selection_is_checked_on_the_storage_owner(storage, tmp_path):  # noqa: F811
    _, ledger, clock = storage
    store = AssetStore(tmp_path, clock)
    ref = await store.put(
        "companion_a", encoded_image("PNG"), "image/png", "chat", inbound_only=True
    )
    images = ImageContext(1)
    msg = with_parts(sample_event(clock), [ImagePart(raw_ref="synthetic")])
    await run_sync(ledger, ledger.claim_inbound, msg)
    key = (msg.event_id, 0)
    assert await run_sync(ledger, ledger.update_media, *key, "ok", ref)
    images.slots[key] = Slot(key, "", 0, "ok", ref, False, False)
    images.numbers[key] = 1
    fetcher, cancel = vision.ImageFetcher(clock, 1024), CancelToken()
    grants = await resolve_image_inputs(images, [1], ledger, store, "companion_a", fetcher, cancel)
    assert await grants[0].read() == encoded_image("PNG")
    await run_sync(ledger, ledger.expire_content, 0)
    with pytest.raises(InvalidImageInput, match="图片 #1 没能加载"):
        await resolve_image_inputs(images, [1], ledger, store, "companion_a", fetcher, cancel)
