"""B26. Synthetic HTTP, scripts and platform receipts only."""

import asyncio
from io import BytesIO

import pytest
from PIL import Image

from clytie.plugin_host.http import HttpBackend
from clytie.sdk.types import HttpResponse, ModelTurn, ReplyImageCandidate

from .test_agent import event, finish, make_agent
from .test_agent_materials import context_text, tool_round
from .test_web_image_context import start_web_reader


def read_page(i=1, **args):
    row = tool_round("read_url", dict(url=f"https://fixture.example/page/{i}", **args))
    row["tool_calls"][0]["call_id"] = f"page-{i}"
    return row


def stored_image(agent, ref):
    # Compare the bytes behind the actual delivery, without granting the test
    # caller a permanent SDK read right.
    store = agent.host.asset_store
    return store.read_resolved(store.resolve(store.snapshot(), agent.cid, ref.asset_id))


def choose(*numbers, text=""):
    return dict(finish="stop", reply_images=list(numbers), text=text)


def picture(n, fmt="PNG", animated=False):
    out = BytesIO()
    image = Image.new("RGB", (8, 8), (0, n, 100))
    options = (
        {"save_all": True, "append_images": [Image.new("RGB", (8, 8), "red")]} if animated else {}
    )
    image.save(out, fmt, **options)
    return out.getvalue()


def photos(channel):
    return [p.asset for m in channel.sent for p in m.parts if p.type == "image"]


def enable_structured_model(agent, monkeypatch):
    # The scripted backend opts in. Keep the stock legacy fixture unchanged.
    from dataclasses import replace

    pid = agent.config["model"]["plugin"]
    current = agent.host.manifests[pid]
    monkeypatch.setitem(
        agent.host.manifests,
        pid,
        replace(current, data={**current.data, "requires": {"sdk": ">=0.43,<1"}}),
    )


async def setup(tmp_path, monkeypatch, *turns, enabled=True, formats=None, **config):
    agent, channel, model = await make_agent(
        tmp_path,
        *turns,
        changes={
            "permissions": {"owner": ["*"], "member": ["read_url"]},
            "web_image_sharing": {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
            if enabled
            else {},
            **config,
        },
    )
    await start_web_reader(agent, monkeypatch)
    enable_structured_model(agent, monkeypatch)
    agent.features = agent.features.model_copy(
        update={"supports_images": True, "supports_image_reply": True}
    )
    model.downloads = []

    async def fetch(self, method, url, **kwargs):
        assert self._public_only
        model.downloads.append(url)
        n = int(url.rsplit("/", 1)[-1])
        if "/page/" in url:
            body = (
                "<article>Fictional scenery"
                + "".join(f'<img src="/photo/{i}">' for i in range(n, n + (1 if n == 3 else 2)))
                + "</article>"
            )
            return HttpResponse(
                status=200, headers={"Content-Type": "text/html"}, body=body.encode()
            )
        return HttpResponse(
            status=200, headers={"Content-Type": "text/plain"}, body=picture(n, *(formats or ()))
        )

    monkeypatch.setattr(HttpBackend, "request", fetch)
    return agent, channel, model


async def wait_for_call(agent, started):
    entered = asyncio.create_task(started.wait())
    drained = asyncio.create_task(agent.drain())
    try:
        done, _ = await asyncio.wait({entered, drained}, return_when=asyncio.FIRST_COMPLETED)
        assert entered in done
    finally:
        entered.cancel()
        if not drained.done():
            # A concurrent drain owns live tasks, so allow it to finish with them.
            drained.add_done_callback(lambda task: task.result())


async def run(agent, **kwargs):
    incoming = event(agent, **kwargs)
    await agent.receive(incoming)
    await agent.drain()
    return incoming


async def test_web_image_reply_receipt(tmp_path, monkeypatch):
    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(2, 1))
    try:
        await run(a)
        assert len(m.requests) == 2, a.ledger.rows("audit")[-4:]
        assert [(v.number, v.image_index) for v in m.requests[-1].reply_image_candidates] == [
            (1, 1),
            (2, 2),
        ], a.ledger.rows("invocation")
        assert len(photos(c)) == 2, a.ledger.rows("audit")[-4:]
        assert all(p.type == "image" for msg in c.sent for p in msg.parts)
        assert [
            s["source_offset"]
            for i in a.ledger.rows("intent")
            for s in i.get("web_image_sources", ())
        ] == [1, 0]
        assert len(m.downloads) == 3
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "stage,code",
    [
        ("task", "other"),
        ("read", "other"),
        ("after_read", "other"),
        ("spoof", "other"),
        ("plugin", "PluginFailure"),
        ("cancel", "cancelled"),
        ("ok", None),
    ],
)
async def test_web_invocation_platform_recheck(tmp_path, monkeypatch, stage, code):
    from clytie.kernel.query import task_view
    from clytie.plugin_host import PluginFailure

    turn = read_page(image_task=stage != "read")
    final = choose(1) if stage == "ok" else choose(text="fictional result")
    a, c, m = await setup(tmp_path, monkeypatch, turn, final)
    features = c.features
    checked = []
    failure = {
        "spoof": type("PluginFailure", (Exception,), {}),
        "plugin": PluginFailure,
        "cancel": asyncio.CancelledError,
    }.get(stage, type("FictionalPrivateName", (Exception,), {}))

    def recheck():
        # Only interrupt the invocation, not the initial offer or the final send.
        if (
            not checked
            and asyncio.current_task() in a.kernel.tasks.values()
            and (stage != "after_read" or m.downloads)
        ):
            checked.append(len(m.downloads))
            if stage != "ok":
                raise failure("fictional private message")
        return features()

    monkeypatch.setattr(c, "features", recheck)
    try:
        await run(a)
        assert checked == [3 if stage == "after_read" else 0]
        assert len(m.downloads) == (3 if stage in {"after_read", "ok"} else 0)
        (row,) = a.ledger.rows("invocation")
        assert bool(row.get("web_images_shareable")) == (stage == "ok")
        assert len(photos(c)) == int(stage == "ok")
        assert any(i.get("web_image_sources") for i in a.ledger.rows("intent")) == (stage == "ok")
        assert len(m.requests) == (1 if stage == "cancel" else 2)
        assert bool(m.requests[-1].reply_image_candidates) == (stage == "ok")
        status = {"ok": "ok", "cancel": "cancelled"}.get(stage, "error")
        assert row["status"] == row["result"]["status"] == status
        expected = {"code": code, "message": ""} if code else None
        assert row["error"] == row["result"]["error"] == expected
        record = a.ledger.get("record", row["trace_id"])
        if record["task_id"]:
            assert "content" not in task_view(a.ledger, record)
            full = task_view(a.ledger, record, full=True)
            assert full["content"]["invocations"][0]["result"] == row["result"]
        evidence = str((row, a.ledger.rows("audit"), a.log.entries, m.requests, c.sent))
        assert (
            "FictionalPrivateName" not in evidence and "fictional private message" not in evidence
        )
    finally:
        await finish(a)


@pytest.mark.parametrize("bad", [True, 1.0, "1", 0, -1])
def test_strict_image_numbers(bad):
    for key in ("number", "image_index"):
        with pytest.raises(ValueError):
            ReplyImageCandidate(**{**dict(number=1, image_index=1), key: bad})
    with pytest.raises(ValueError):
        ModelTurn(finish="stop", usage={}, reply_images=[bad])


@pytest.mark.parametrize("numbers", [[1, 1], [1, 2, 3, 4, 5]])
def test_selection_group_limits(numbers):
    with pytest.raises(ValueError):
        ModelTurn(finish="stop", usage={}, reply_images=numbers)


@pytest.mark.parametrize(
    "mode",
    [
        "disabled",
        "scope",
        "excluded",
        "unlisted",
        "no_vision",
        "no_selection",
        "private",
        "no_grant",
    ],
)
async def test_sharing_is_opt_in(tmp_path, monkeypatch, mode):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        choose(text="fixture [图片 #1]"),
        enabled=mode != "disabled",
    )
    try:
        policy = a.config["web_image_sharing"]
        if mode == "scope":
            policy["scope"] = {"group": []}
        if mode == "excluded":
            policy["scope"] = {"exclude": ["member"]}
        if mode == "unlisted":
            policy["sources"][0]["plugin"] = "replacement"
        if mode == "private":
            policy["scope"] = {"private": []}
        if mode == "no_grant":
            rt = a.host.runtimes[a.cid, "web-tools"]
            monkeypatch.setattr(
                rt, "granted_permissions", rt.granted_permissions - {"network.public"}
            )
        if mode in ("no_vision", "no_selection"):
            a.features = a.features.model_copy(
                update=dict(supports_images=mode != "no_vision", supports_image_reply=False)
            )
        await run(
            a,
            **(
                {} if mode == "private" else dict(scene="public_group", mention=True, role="member")
            ),
        )
        assert len(m.requests) == 2 and not m.requests[-1].reply_image_candidates
        assert not photos(c)
        assert not any(i.get("web_images_shareable") for i in a.ledger.rows("invocation"))
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "kind,animated",
    [(k, v) for k in ("GIF", "PNG", "WEBP") for v in (False, True)] + [("JPEG", False)],
)
async def test_static_normalization_and_first_frame_notice(tmp_path, monkeypatch, kind, animated):
    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(), choose(2, 1), formats=(kind, animated)
    )
    reader = a.host.asset_store.bind(a.cid, "fake-channel")
    old = c.send
    orig = c.features
    c.features = lambda: orig().model_copy(
        update=dict(
            media_limits={
                "image": {"max_bytes": 5000, "formats": ["image/png", "image/webp", "image/jpeg"]}
            }
        )
    )
    seen = []

    async def capture(intent, cancel):
        for part in intent.parts:
            if part.type == "image":
                seen.append(await reader.read(part.asset.asset_id))
        return await old(intent, cancel)

    c.send = capture
    try:
        await run(a)
        assert len(seen) == 2
        for ref in photos(c):
            for method in (reader.info, reader.read, reader.path):
                with pytest.raises(KeyError):
                    await method(ref.asset_id)
        assert all(not getattr(Image.open(BytesIO(data)), "is_animated", False) for data in seen)
        if animated:
            assert "第1、2张" in c.sent[0].parts[0].text
            with pytest.raises(KeyError):
                await reader.read(photos(c)[0].asset_id)
        else:
            assert c.sent[0].parts[0].type == "image"
        if kind == "JPEG":
            assert seen == [picture(i, kind) for i in (2, 1)]
        if kind == "GIF":
            assert photos(c)[0].media_type == "image/png"
    finally:
        await finish(a)


async def test_take_image_task_and_light_followup(tmp_path, monkeypatch):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(image_task=True),
        read_page(3, image_task=True),
        choose(3, 1),
    )
    try:
        await run(a)
        r = a.ledger.rows("record")[0]
        assert r["kind"] == "task" and r["task_timeout_seconds"] == min(
            600, a.kernel.max_task_seconds
        )
        assert len(photos(c)) == 2 and c.reacts
        assert r["tool_rounds"] == 2 and r["model_calls"] == 3
        assert (
            len([item for item in a.ledger.rows("audit") if item["kind"] == "task.slot_acquired"])
            == 1
        )
    finally:
        await finish(a)


def group(a, role="owner", **kw):
    return event(a, mention=True, scene="public_group", role=role, **kw)


@pytest.mark.parametrize("expire_first", [False, True])
async def test_two_page_cropped_reply_and_quoted_resend(tmp_path, monkeypatch, expire_first):
    """A16. Exercise the real CLI encoder/decoder with no executable or external network."""
    import importlib.util
    import json
    import re
    import sys
    from pathlib import Path

    from clytie.sdk.types import ImagePart, ProcessResult

    from .test_agent_placeholders import with_parts

    root = Path(__file__).resolve().parents[1] / "plugins" / "cli-model"
    spec = importlib.util.spec_from_file_location(
        "fictional_cli", root / "plugin.py", submodule_search_locations=[str(root)]
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    protocol = sys.modules[spec.name + ".protocol"]

    async def select(req, cancel):
        profile = dict(schema_flag=True, image_flag=True, output="text", max_images=2)
        _, _, images, choices = await protocol.prepare(
            req, None, profile, a.host.asset_store.bind(a.cid, "fake-model"), cancel, a.log
        )
        assert len(images) == 2 and choices.images == {3: 1, 4: 2}
        data = json.dumps(dict(result=dict(type="image_reply", images=[4, 3], text=""))).encode()
        return protocol.decode(
            ProcessResult(returncode=0, stdout=data, stderr=b"", truncated=False), profile, choices
        )

    picked = []

    async def view(req, cancel):
        assert not req.reply_image_candidates
        text = context_text(req)
        hit = re.search(r"第2张：\s*\[网页图片 #(\d+)", text)
        assert hit, text
        picked.append(int(hit[1]))
        return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": picked}))

    async def again(req, cancel):
        assert [x.number for x in req.reply_image_candidates] == picked
        return ModelTurn(usage={}, **choose(*picked))

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), read_page(3), select, view, again)
    try:
        from clytie.sdk.types import MediaContent

        original_features = c.features()
        c.features = lambda: original_features.model_copy(update={"supports_media_fetch": True})

        async def fetch_media(part, cancel):
            return MediaContent(data=picture(9), media_type="image/png")

        c.fetch_media = fetch_media
        incoming = group(a)
        incoming = with_parts(incoming, [*incoming.message.parts, ImagePart(raw_ref="fictional")])
        await a.receive(incoming)
        await a.drain()
        assert [x.number for x in m.requests[-1].reply_image_candidates] == [2, 3, 4]
        assert len(photos(c)) == 2, a.ledger.rows("audit")[-3:]
        original = list(photos(c))
        assert [stored_image(a, ref) for ref in original] == [picture(3), picture(2)]
        assert len([i for i in c.sent if i.parts[0].type == "image"]) == 2
        receipts = [r for r in a.ledger.rows("intent") if r.get("web_image_sources")]
        assert len(receipts) == 2
        if expire_first:
            expired_id = receipts[0]["web_image_sources"][0]["invocation_id"]
            with a.ledger.transaction():
                invocation = a.ledger.get("invocation", expired_id)
                invocation["result"] = None
                invocation.pop("web_images_shareable")
                a.ledger.put("invocation", expired_id, invocation)
        a.clock.advance(25 * 3600)
        await a.receive(group(a, "member", reply_to=incoming.message.ref))
        await a.drain()
        if expire_first:
            assert "第1张：已失效" in context_text(m.requests[-1])
        assert picked and picked != [3], context_text(m.requests[-1])
        assert photos(c) == original + [original[1]], context_text(m.requests[-1])
        sent = [i for i in a.ledger.rows("intent") if i.get("web_image_sources")]
        assert sent[:2] == receipts and sent[1]["web_image_sources"] == sent[2]["web_image_sources"]
        assert all(i["status"] == "sent" for i in sent)
        assert "https://fixture.example/page/1" in context_text(m.requests[-1])
        a.config["permissions"]["member"] = []
        m.turns.append(choose(*picked))
        await a.receive(group(a, "member", reply_to=incoming.message.ref))
        await a.drain()
        assert not m.requests[-1].reply_image_candidates and len(photos(c)) == 3
    finally:
        await finish(a)


@pytest.mark.parametrize("mark", ["first", "second", "none", "denied"])
async def test_search_acceptance_before_network_and_concurrent_chat(tmp_path, monkeypatch, mark):
    from clytie.sdk.types import ToolResult

    search = tool_round(
        "search_web", {"query": "fictional", "image_task": mark in ("first", "denied")}
    )
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        search,
        read_page(image_task=mark == "second"),
        choose(1),
        enabled=mark != "denied",
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    observed = []

    async def lookup(plan, inv, cancel):
        observed.append(bool(inv.task_id))
        if mark == "first":
            entered.set()
            await release.wait()
        return ToolResult(
            status="ok",
            data={},
            content="fictional",
            call_id="fictional-call",
            material=dict(
                title="fixture",
                text="fictional",
                sources=[{"url": "https://fixture.example/page/1", "title": "fixture"}],
            ),
        )

    search_tool = next(
        r.implementation for r in a.host.registrations(a.cid, "tool") if r.key == "search_web"
    )
    monkeypatch.setattr(search_tool, "execute", lookup)
    try:
        await a.receive(group(a))
        if mark == "first":
            await wait_for_call(a, entered)
            await a.clock.drain(100)
            assert c.reacts
            m.turns.appendleft(choose(text="concurrent"))
            await a.receive(group(a, "member", text="fictional second request"))
            await a.clock.drain(800)
            assert any(p.text == "concurrent" for i in c.sent for p in i.parts if p.type == "text")
            release.set()
        await a.drain()
        record = a.ledger.rows("record")[0]
        assert observed == ([] if mark == "denied" else [mark == "first"])
        assert bool(record["task_id"]) == (mark in ("first", "second"))
        assert record["model_calls"] == 3 and record["tool_rounds"] == 2
        if mark == "first":
            assert "fictional second request" in context_text(m.requests[-1])
        assert len(photos(c)) == int(mark != "denied")
    finally:
        release.set()
        await finish(a)


@pytest.mark.parametrize("outcome", ["failed", "unknown"])
@pytest.mark.parametrize("marked", [True, False])
async def test_first_frame_notification_must_be_delivered(tmp_path, monkeypatch, marked, outcome):
    from clytie.sdk.types import Receipt

    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(image_task=marked), choose(1), formats=("GIF", True)
    )

    async def send(intent, cancel):
        c.sent.append(intent)
        return Receipt(intent_id=intent.intent_id, status=outcome, at=a.clock.now())

    c.send = send
    try:
        await run(a)
        assert len(c.sent) == 1 and not photos(c) and "第一帧" in c.sent[0].parts[0].text
    finally:
        await finish(a)


async def test_one_tool_timeout_does_not_end_task(tmp_path, monkeypatch):
    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(image_task=True), read_page(4), choose(1)
    )
    orig = HttpBackend.request
    started = asyncio.Event()

    async def stalled(self, method, url, **kwargs):
        if url.endswith("/page/1"):
            started.set()
            await asyncio.Event().wait()
        return await orig(self, method, url, **kwargs)

    monkeypatch.setattr(HttpBackend, "request", stalled)
    try:
        await a.receive(event(a))
        await wait_for_call(a, started)
        await a.clock.advance_and_drain(35 + a.kernel.grace)
        await a.drain()
        r = a.ledger.rows("record")[0]
        assert r["exec_status"] == "ok" and not r["cancelled"]
        assert len(photos(c)) == 1 and len(m.requests) == 3
        assert a.ledger.rows("invocation")[0]["status"] == "error"
    finally:
        await finish(a)


@pytest.mark.parametrize("marked", [True, False])
async def test_scope_changed_before_registration_drops_claim(tmp_path, monkeypatch, marked):
    async def revoke(req, cancel):
        assert len(req.reply_image_candidates) == 2
        a.config["web_image_sharing"] = {}
        return ModelTurn(usage={}, **choose(1, text="" if marked else "fictional sent"))

    a, c, m = await setup(tmp_path, monkeypatch, read_page(image_task=marked), revoke)
    try:
        await run(a)
        assert not c.sent
    finally:
        await finish(a)


async def test_proactive_page_daily_limit_and_no_task(tmp_path, monkeypatch):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        choose(1),
        read_page(4),
        choose(text=""),
        proactive={"tools": {"read_url": {"daily": 1}}},
    )
    try:
        for _ in range(2):
            await a.submit("owner_private", topic="fixture", reason="fixture", tools=True)
            await a.drain()
        assert len(photos(c)) == 1 and len(m.downloads) == 3
        assert not any(r["task_id"] for r in a.ledger.rows("record"))
        assert "read_url" not in m.requests[-1].callable_tools
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "code,selecting,expected",
    [
        ("invalid_response", True, 1),
        ("invalid_response", False, 2),
        ("transient", True, 2),
        ("refusal", True, 1),
        ("incomplete_response", True, 1),
        ("content_filter", True, 1),
        ("content_policy_violation", True, 1),
        ("safety_violation", True, 1),
        ("moderation_blocked", True, 1),
        ("moderation_blocked", False, 2),
    ],
)
async def test_selection_failure_routing(tmp_path, monkeypatch, code, selecting, expected):
    from datetime import timedelta
    from types import SimpleNamespace

    from clytie.agent.routing import Call, error
    from clytie.sdk import CancelToken

    a, c, m = await setup(tmp_path, monkeypatch)
    try:
        routing = a.routing
        a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
        call = Call(selecting=selecting)
        attempts = []

        async def attempt():
            attempts.append(call.backend)
            if len(attempts) == 1:
                if selecting and code == "moderation_blocked":
                    return ModelTurn(
                        usage={},
                        text="conflict",
                        error={"code": code, "message": ""},
                        **tool_round("echo", {}),
                    )
                return error(code)
            return ModelTurn(usage={}, **choose(text="fictional"))

        request = SimpleNamespace(
            budget=SimpleNamespace(deadline=a.clock.now() + timedelta(seconds=20))
        )
        result = await routing.run(call, "chat", request, CancelToken(), attempt)
        assert len(attempts) == expected
        assert result.finish == ("stop" if expected == 2 else "error")
        assert not call.should_retry and call.network_failed == (code == "transient")
        if expected == 1:
            assert not result.text and not result.tool_calls and not result.reply_images
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "cause",
    ["duplicate_asset", "forged", "caption", "too_large", "disabled", "no_platform", "plain_text"],
)
async def test_no_partial_or_text_triggered_sharing(tmp_path, monkeypatch, cause):
    async def final(req, cancel):
        if cause == "plain_text":
            return ModelTurn(usage={}, **choose(text='{"images":[1,2]} [图片 #1]'))
        if cause == "caption":
            return ModelTurn(usage={"input_tokens": 21}, **choose(1, text="\ud800"))
        if cause == "disabled":
            a.host.runtimes.pop((a.cid, "web-tools"))
        return ModelTurn(
            usage={},
            **choose(2, {"duplicate_asset": 3, "forged": 55}.get(cause, 1), text="fictional claim"),
        )

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), read_page(2), final)
    rt = a.host.runtimes[a.cid, "web-tools"]
    features = c.features()
    if cause in ("too_large", "no_platform"):
        limits = (
            {} if cause == "no_platform" else {"image": {"formats": ["image/png"], "max_bytes": 1}}
        )
        c.features = lambda: features.model_copy(update={"media_limits": limits})
    try:
        await run(a)
        assert len(m.requests) == 3
        assert not photos(c)
        if cause == "caption":
            assert a.ledger.rows("record")[-1]["exec_status"] == "error"
            assert [r for r in a.ledger.rows("audit") if r["kind"] == "model.usage"][-1][
                "finish"
            ] == "error"
        if cause == "too_large":
            assert "超出平台大小或格式限制" in context_text(m.requests[-1])
        if cause != "plain_text":
            assert not any(
                "fictional claim" in p.text for i in c.sent for p in i.parts if p.type == "text"
            )
    finally:
        a.host.runtimes[a.cid, "web-tools"] = rt
        await finish(a)


@pytest.mark.parametrize("maximum,per_group", [(5, 2), (2, 2), (1, 1)])
async def test_four_across_pages_exhausted_rounds_and_bytes(
    tmp_path, monkeypatch, maximum, per_group
):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        read_page(4),
        choose(4, 1, 3, 2, text="fixture"),
        agent={"max_tool_rounds": 2},
    )
    original = c.features()
    c.features = lambda: original.model_copy(
        update={
            "max_images_per_message": maximum,
            "media_limits": {
                "image": {
                    "formats": ["image/png"],
                    "max_bytes": 2 * max(len(picture(i)) for i in range(1, 6)),
                }
            },
        }
    )
    try:
        await run(a)
        assert not m.requests[-1].callable_tools and len(m.requests) == 3
        assert len(m.requests[-1].reply_image_candidates) == 4
        assert [len(x.parts) for x in c.sent] == [1] + [per_group] * (4 // per_group)
        assert c.sent[0].parts[0].text == "fixture"
        assert [stored_image(a, p) for p in photos(c)] == [picture(i) for i in [5, 1, 4, 2]]
        assert len(m.downloads) == 6
        assert [
            src["source_offset"]
            for i in a.ledger.rows("intent")
            for src in i.get("web_image_sources", ())
        ] == [1, 0, 0, 1]
    finally:
        await finish(a)


@pytest.mark.parametrize("mode", ["unknown", "revoke", "exception"])
async def test_recheck_each_group_and_no_unknown_retry(tmp_path, monkeypatch, mode):
    from clytie.assets.store import AssetError
    from clytie.sdk.types import Receipt

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(1, 2), formats=("GIF", True))
    original = c.send
    reader = a.host.asset_store.bind(a.cid, "fake-channel")
    visited = []

    async def send(intent, cancel):
        if intent.parts[0].type == "image":
            key = intent.parts[0].asset.asset_id
            visited.append(key)
            assert await reader.read(key)
            with pytest.raises(AssetError):
                await reader.path(key)
            if mode == "exception":
                raise RuntimeError("fixture")
            if mode == "unknown":
                return Receipt(intent_id=intent.intent_id, status="unknown", at=a.clock.now())
            a.config["web_image_sharing"]["scope"] = {"private": []}
        return await original(intent, cancel)

    c.send = send
    try:
        await run(a)
        assert len(visited) == len(set(visited)) > 0
        if mode == "revoke":
            assert len(photos(c)) == len(visited) == 1
        else:
            assert not photos(c)
            assert any(i["status"] == "unknown" for i in a.ledger.rows("intent"))
        for key in visited:
            with pytest.raises(KeyError):
                await reader.read(key)
    finally:
        await finish(a)


@pytest.mark.parametrize("enabled", [True, False])
async def test_plain_reply_has_one_call_and_private_ability_visibility(
    tmp_path, monkeypatch, enabled
):
    a, c, m = await setup(tmp_path, monkeypatch, enabled=enabled)
    try:
        if enabled:
            a.config["web_image_sharing"]["scope"] = {"private": ["owner"], "group": []}
        await run(a)
        assert len(m.requests) == 1
        assert ("分享网页图片" in context_text(m.requests[0])) == enabled
        await a.receive(group(a, "member"))
        await a.drain()
        assert len(m.requests) == 2
        assert "分享网页图片" not in context_text(m.requests[-1])
        assert not m.downloads
    finally:
        await finish(a)


async def test_sharing_with_production_storage_owner(tmp_path, monkeypatch):
    import yaml

    from clytie.sdk.testing import MockClock
    from clytie.supervisor.companion import Companion

    from .test_agent import ScriptModel
    from .test_config import write_yaml
    from .test_storage_agent_lifecycle import inbound, private_home

    home = private_home(tmp_path)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_bytes())
    config["plugins"]["web-tools"] = {
        "enabled": True,
        "config": {"model": "fictional", "credential": "offline"},
    }
    config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
    write_yaml(path, config)

    async def direct(self, method, url, **kw):
        return HttpResponse(status=200, headers={"content-type": "image/png"}, body=picture(1))

    monkeypatch.setattr(HttpBackend, "request", direct)
    runtime = Companion(home, "companion_a", MockClock())
    await runtime.start()
    try:
        a = runtime.agent
        enable_structured_model(a, monkeypatch)
        model = ScriptModel(read_page(), choose(1))
        a.features = model.features().model_copy(
            update={"supports_images": True, "supports_image_reply": True}
        )
        monkeypatch.setattr(a.model, "generate", model.generate)
        channel = next(iter(runtime.channels.values()))
        features = channel.features()
        monkeypatch.setattr(
            channel,
            "features",
            lambda: features.model_copy(
                update={"media_limits": {"image": {"max_bytes": 1024, "formats": ["image/png"]}}}
            ),
        )
        await a.receive(inbound(runtime))
        await a.drain()
        assert len(model.requests) == 2
        assert len(model.requests[-1].reply_image_candidates) == 1
        from clytie.backup.coordination import run_sync

        rows = await run_sync(a.ledger, a.ledger.rows, "intent")
        assert any(i.get("web_image_sources") for i in rows)
    finally:
        await runtime.stop("wait")


async def test_mixed_batch_ack_only_after_first_effective_mark(tmp_path, monkeypatch):
    first = read_page()
    first["tool_calls"].extend(read_page(4, image_task=True)["tool_calls"])
    first["text"] = "fictional acceptance"
    a, c, m = await setup(tmp_path, monkeypatch, first, choose(2))
    original = c.features()
    c.features = lambda: original.model_copy(update={"supports_react": False})
    observed = []
    request = HttpBackend.request

    async def observe(self, method, url, **kwargs):
        if "/page/" in url:
            observed.append(len(c.sent))
        return await request(self, method, url, **kwargs)

    monkeypatch.setattr(HttpBackend, "request", observe)
    try:
        await run(a)
        assert observed == [0, 1]
        assert len(m.requests) == 2
        assert c.sent[0].parts[0].text == "fictional acceptance"
        assert len(photos(c)) == 1
        task = a.ledger.rows("record")[0]["task_id"]
        assert task and any(task in p.text for i in c.sent for p in i.parts if p.type == "text")
    finally:
        await finish(a)


async def test_rewrite_cannot_resurrect_images(tmp_path, monkeypatch):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        choose(1, text="fictional unsafe"),
        choose(text="safe result"),
    )
    original = a.outbound.check

    async def check(text, *args, **kwargs):
        if "fictional unsafe" in text:
            return {"privacy": ["fictional"]}
        return await original(text, *args, **kwargs)

    monkeypatch.setattr(a.outbound, "check", check)
    try:
        await run(a)
        assert len(m.requests) == 3 and not m.requests[-1].reply_image_candidates
        assert not photos(c)
        assert [i.parts[0].text for i in c.sent] == ["safe result"]
    finally:
        await finish(a)


@pytest.mark.parametrize("mode", ["group", "original", "unselected", "same_hash", "unknown"])
async def test_history_group_and_original_references(tmp_path, monkeypatch, mode):
    from clytie.sdk.types import Receipt

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        read_page(2),
        choose(3, 1) if mode != "unselected" else choose(text="fixture"),
    )
    if mode == "unknown":

        async def uncertain(intent, cancel):
            c.sent.append(intent)
            return Receipt(intent_id=intent.intent_id, status="unknown", at=a.clock.now())

        c.send = uncertain
    try:
        original = await run(a)
        if mode == "same_hash":
            sent = next(i for i in a.ledger.rows("intent") if i.get("web_image_sources"))
            assert sent["web_image_sources"][0] == dict(
                invocation_id=a.ledger.rows("invocation")[1]["invocation_id"], source_offset=0
            )
        target = original.message.ref
        if mode == "group":
            target = target.model_copy(update={"platform_message_id": "out-" + c.sent[1].intent_id})
        a.clock.advance(26 * 3600)
        await run(a, reply_to=target)
        shown = context_text(m.requests[-1])
        assert not m.requests[-1].reply_image_candidates
        if mode == "unknown":
            assert "次序无法确定" in shown
        elif mode == "group":
            assert "引用的这条分享" in shown and "第2张：" not in shown
            assert "https://fixture.example/page/1" in shown
        else:
            assert "引用请求当时读到的图" in shown
            assert "https://fixture.example/page/2" in shown
            if mode != "unselected":
                assert "第2张：" in shown
    finally:
        await finish(a)


async def test_second_authorized_viewer_never_inherits_read_only_source(tmp_path, monkeypatch):
    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(text="fixture"), enabled=False)
    try:
        original = group(a)
        await a.receive(original)
        await a.drain()
        a.config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
        a.clock.advance(16 * 60)
        m.turns.extend([tool_round("core_view_image", {"numbers": [1]}), choose(1)])
        await a.receive(group(a, "member", reply_to=original.message.ref))
        await a.drain()
        assert any(p.type == "image" for msg in m.requests[-1].messages for p in msg.parts)
        assert not m.requests[-1].reply_image_candidates and not photos(c)
    finally:
        await finish(a)


async def test_independent_provider_upgrade_and_replacement(tmp_path, monkeypatch):
    import json

    from clytie.agent.web_sharing import Sharing

    from .host_helpers import ROOT, enable, plugin

    pid = "example-page"
    decl = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())["contributes"][
        "tools"
    ][0]
    decl.update(name="example_page", light=True, heavy=False)

    def install(name, version, legacy=False):
        path = plugin(
            tmp_path,
            name,
            source=(ROOT / "plugins/echo-tool/plugin.py").read_text(encoding="utf8"),
            permissions=["network.public", "assets.write"],
            version=version,
            requires={"sdk": ">=0.43,<1"},
            contributes={"tools": [decl if legacy else dict(decl, web_image_source=True)]},
        )
        return path

    install(pid, "1.0.0", True)
    a, c, m = await make_agent(tmp_path)
    a.features = a.features.model_copy(
        update={"supports_images": True, "supports_image_reply": True}
    )
    incoming = event(a)
    sharing = Sharing(a, incoming.conversation, incoming.message.sender)
    a.config["web_image_sharing"] = {"sources": [{"plugin": pid, "tool": "example_page"}]}

    async def activate(name):
        a.config["plugins"][name] = {"enabled": True, "config": {}}
        a.host.configure(a.cid, plugins=a.config["plugins"])
        await enable(a.host, name)
        enable_structured_model(a, monkeypatch)

    try:
        await activate(pid)
        assert not sharing.sources()
        await a.host.apply(a.host.plan_disable(a.cid, pid).plan_id)
        install(pid, "1.1.0")
        await activate(pid)
        assert sharing.sources() == {(pid, "example_page")}
        await a.host.apply(a.host.plan_disable(a.cid, pid).plan_id)
        assert not sharing.sources()
        await a.host.apply(a.host.plan_uninstall(a.cid, pid).plan_id)
        assert not sharing.sources()
        install("alternate-page", "1.0.0")
        await activate("alternate-page")
        assert not sharing.sources()
        a.config["web_image_sharing"]["sources"][0]["plugin"] = "alternate-page"
        assert sharing.sources() == {("alternate-page", "example_page")}
    finally:
        await finish(a)


async def test_old_model_even_with_feature_does_not_opt_in(tmp_path, monkeypatch):
    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(text="fixture"))
    try:
        a.host.refresh()
        await run(a)
        assert len(m.requests) == 2
        assert not m.requests[-1].reply_image_candidates
        assert not photos(c)
    finally:
        await finish(a)


@pytest.mark.parametrize("pause", ["paused", "admission", "protection", "whitelist"])
async def test_proactive_recheck_before_selection(tmp_path, monkeypatch, pause):
    async def change(req, cancel):
        assert req.reply_image_candidates
        if pause == "paused":

            async def paused():
                return {"paused": True}

            monkeypatch.setattr(a.proactive_pause, "status", paused)
        elif pause == "admission":

            async def deny(*args):
                return "not_registered"

            monkeypatch.setattr(a.admission, "checked_reason", deny)
        elif pause == "protection":
            monkeypatch.setattr(
                a,
                "protection",
                type("Guard", (), {"active": True, "update": lambda self, q: None})(),
            )
        else:
            a.config["proactive"]["tools"] = {}
        return ModelTurn(usage={}, **choose(1, text="fixture"))

    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(), change, proactive={"tools": {"read_url": {"daily": 2}}}
    )
    try:
        await a.submit("owner_private", topic="fixture", reason="fixture", tools=True)
        await a.drain()
        assert len(m.requests) == 2 and m.requests[-1].reply_image_candidates
        assert not c.sent
        assert a.ledger.rows("record")[0]["proactive_result"] == "declined"
    finally:
        await finish(a)


async def test_same_group_new_member_and_lost_admission(tmp_path, monkeypatch):
    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(2))
    try:
        source = group(a, "member")
        await a.receive(source)
        await a.drain()
        assert len(photos(c)) == 1
        a.clock.advance(26 * 3600)
        a.admission.conversations.pop(source.conversation.conversation_id)
        await a.receive(group(a, reply_to=source.message.ref))
        await a.drain()
        assert len(m.requests) == 2 and len(photos(c)) == 1
    finally:
        await finish(a)


@pytest.mark.parametrize("outcome", ["ok", "partial", "cleared"])
async def test_eight_then_three_beyond_ten_materials(tmp_path, monkeypatch, outcome):
    import re

    from clytie.sdk.types import Receipt

    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(), read_page(4), read_page(6), read_page(8), choose(8, 3)
    )
    send = c.send
    rejected = False

    async def deliver(intent, cancel):
        nonlocal rejected
        if not rejected:
            rejected = True
            return Receipt(
                intent_id=intent.intent_id,
                status="failed",
                at=a.clock.now(),
                error={"code": "invalid_request", "message": ""},
            )
        return await send(intent, cancel)

    if outcome == "partial":
        c.send = deliver
    try:
        original = await run(a)
        assert len(m.requests) == 5
        assert [stored_image(a, p) for p in photos(c)] == (
            [picture(4)] if outcome == "partial" else [picture(9), picture(4)]
        )
        if outcome == "cleared":
            first = next(i for i in a.ledger.rows("intent") if i.get("web_image_sources"))
            with a.ledger.transaction():
                first.pop("web_image_sources")
                first["parts"] = None
                a.ledger.put("intent", first["intent_id"], first)
        # The original sources fall out of the ten automatic material slots.
        for offset in (20, 30, 40):
            a.clock.advance(60)
            m.turns.extend(
                [*(read_page(n) for n in range(offset, offset + 4)), choose(text="fixture")]
            )
            await run(a)
        a.clock.advance(16 * 60)
        await run(a, reply_to=original.message.ref)
        text = context_text(m.requests[-1])
        if outcome == "cleared":
            assert "次序无法确定" in text
            return
        position = 1 if outcome == "partial" else 2
        hit = re.search(rf"第{position}张：\s*\[网页图片 #(\d+)", text)
        assert hit and int(hit[1]) != 3
        number = int(hit[1])
        m.turns.extend([tool_round("core_view_image", {"numbers": [number]}), choose(number)])
        await run(a, reply_to=original.message.ref)
        assert len(photos(c)) == (2 if outcome == "partial" else 3)
        assert stored_image(a, photos(c)[-1]) == picture(4)
        assert len(m.downloads) == 48
    finally:
        await finish(a)


async def test_web_receipt_cleanup_does_not_extend_source_lifetime(tmp_path, monkeypatch):
    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(1))
    try:

        async def last(req, cancel):
            a.clock.advance(1)
            return ModelTurn(usage={}, **choose(1))

        m.turns[-1] = last
        await run(a)
        intent = c.sent[-1]
        a.clock.advance(24 * 60 * 60 - 1)
        a.ledger.expire_content(1)
        target = a.ledger.get("intent", intent.intent_id)
        assert target["status"] == "sent" and target["web_image_sources"] == [None]
        assert not a.ledger.rows("invocation")[0].get("web_images_shareable")
        a.clock.advance(1)
        a.ledger.expire_content(1)
        assert "web_image_sources" not in a.ledger.get("intent", intent.intent_id)
        assert a.ledger.get("intent", intent.intent_id)["status"] == "sent"
    finally:
        await finish(a)


async def test_web_images_follow_independent_products_once(tmp_path, monkeypatch):
    from .test_agent_asset_groups import asset
    from .test_task_ack import tool_turn

    a, c, m = await setup(
        tmp_path, monkeypatch, tool_turn(text=""), read_page(), choose(1, text="fictional final")
    )
    product = asset(7)
    echo = next(r.implementation for r in a.host.registrations(a.cid, "tool") if r.key == "echo")
    run_echo = echo.execute

    async def generate(plan, inv, cancel):
        result = await run_echo(plan, inv, cancel)
        return result.model_copy(update={"assets": [product]})

    monkeypatch.setattr(echo, "execute", generate)
    try:
        await run(a)
        assert len(c.sent) == 3
        assert c.sent[0].parts[0].text.startswith("fictional final")
        assert photos(c)[0] == product
        assert stored_image(a, photos(c)[1]) == picture(1)
        assert [
            bool(a.ledger.get("intent", i.intent_id).get("web_image_sources")) for i in c.sent
        ] == [False, False, True]
    finally:
        await finish(a)


@pytest.mark.parametrize("cancel", [True, False])
async def test_marked_request_cancel_or_record_deadline(tmp_path, monkeypatch, cancel):
    start = asyncio.Event()
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(image_task=True),
        choose(1),
        tasks={"default_deadline_seconds": 10},
    )

    async def hold(self, method, url, **kwargs):
        start.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(HttpBackend, "request", hold)
    try:
        incoming = group(a)
        trace = await a.receive(incoming)
        await wait_for_call(a, start)
        if cancel:
            stopping = asyncio.create_task(a.receive(event(a, "停", scene="public_group")))
            await a.clock.advance_and_drain(a.kernel.grace)
            await stopping
        else:
            await a.clock.advance_and_drain(10 + a.kernel.grace)
        await a.drain()
        record = a.ledger.get("record", trace)
        assert record["task_timeout_seconds"] == 10 and record["cancelled"]
        assert not photos(c)
        assert not any(row.get("web_images_shareable") for row in a.ledger.rows("invocation"))
        assert len(m.requests) == 1
    finally:
        await finish(a)


@pytest.mark.parametrize("marked", [True, False])
async def test_source_disappears_inside_registration(tmp_path, monkeypatch, marked):
    a, c, _ = await setup(
        tmp_path,
        monkeypatch,
        read_page(image_task=marked),
        choose(1, text="" if marked else "fictional claim"),
    )
    original = a.ledger.seal

    def expire(*args, **kwargs):
        if kwargs.get("web_sources"):
            row = a.ledger.rows("invocation")[0]
            with a.ledger.transaction():
                row.pop("web_images_shareable")
                a.ledger.put("invocation", row["invocation_id"], row)
        return original(*args, **kwargs)

    monkeypatch.setattr(a.ledger, "seal", expire)
    try:
        await run(a)
        assert not c.sent and all(i.get("status_reaction") for i in a.ledger.rows("intent"))
        assert a.ledger.rows("record")[0]["exec_status"] == "ok"
    finally:
        await finish(a)


async def test_queued_image_search_loses_admission(tmp_path, monkeypatch):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(image_task=True),
        choose(text=""),
        tasks={"max_concurrent": 1},
    )
    slots = a.kernel.task_slots
    slots.request("occupied", None)
    try:
        trace = await a.receive(group(a))
        await a.clock.drain(600)
        assert trace in slots.pending and not m.downloads

        async def deny(*args):
            return "not_registered"

        monkeypatch.setattr(a.admission, "checked_reason", deny)
        slots.release("occupied")
        await a.drain()
        assert not m.downloads and not photos(c)
        assert a.ledger.rows("invocation")[0]["status"] == "denied"
    finally:
        slots.release("occupied")
        await finish(a)


@pytest.mark.parametrize("numbers", [(3,), (4, 2, 3, 1)])
async def test_search_to_two_pages_with_followup_sources(tmp_path, monkeypatch, numbers):
    from clytie.sdk.types import ToolResult

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        tool_round("search_web", {"query": "fictional scenery"}),
        read_page(1),
        read_page(5),
        choose(*numbers),
    )
    urls = ["https://fixture.example/page/1", "https://fixture.example/page/5"]

    async def lookup(plan, inv, cancel):
        return ToolResult(
            status="ok",
            data={},
            content=" ".join(urls),
            call_id="fixture",
            material=dict(
                title="fixture",
                text="fixture",
                sources=[{"url": url, "title": "fixture"} for url in urls],
            ),
        )

    search = next(
        r.implementation for r in a.host.registrations(a.cid, "tool") if r.key == "search_web"
    )
    monkeypatch.setattr(search, "execute", lookup)
    try:
        original = await run(a)
        assert len(m.requests) == 4
        assert len(photos(c)) == len(numbers)
        assert all(p.type == "image" for i in c.sent for p in i.parts)
        assert [u for u in m.downloads if "/page/" in u] == urls
        assert [stored_image(a, p) for p in photos(c)] == [
            picture(n if n <= 2 else n + 2) for n in numbers
        ]
        await run(a, reply_to=original.message.ref, text="fictional source question")
        reply = context_text(m.requests[-1]).split("引用请求的分享（按实际送达顺序）")[-1]
        assert "第1张" in reply
        for position, n in enumerate(numbers, 1):
            row = reply.split(f"第{position}张：")[1].split("发现于 ")[1]
            assert row.startswith(urls[int(n > 2)])
        assert len(m.downloads) == 6
    finally:
        await finish(a)


async def test_multiple_recent_shares_ask_before_interpreting_positions(tmp_path, monkeypatch):
    async def select_current(req, cancel):
        number = req.reply_image_candidates[0].number
        assert number != 1
        return ModelTurn(usage={}, **choose(number))

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        choose(2),
        read_page(6),
        select_current,
        choose(text="fixture"),
    )
    try:
        await run(a)
        await run(a)
        assert len(photos(c)) == 2
        await run(a)
        assert "有多组分享，指代不清时先问" in context_text(m.requests[-1])
        assert not m.requests[-1].reply_image_candidates
    finally:
        await finish(a)


@pytest.mark.parametrize("visual,selecting", [(False, False), (True, False)])
async def test_no_selection_on_text_or_vision_only_backend(
    tmp_path, monkeypatch, visual, selecting
):
    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(text="fixture"))
    a.features = a.features.model_copy(
        update=dict(supports_images=visual, supports_image_reply=selecting)
    )
    try:
        await run(a)
        assert not m.requests[-1].reply_image_candidates and not photos(c)
        assert "分享网页图片" not in context_text(m.requests[0])
        assert c.sent[-1].parts[0].text == "fixture"
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "path",
    [
        "/token/mockOpaqueValue/p",
        "/%2573igned%252FmockOpaqueValue",
        "/temp-auth/mockOpaqueValue",
        "/a/b?X-Amz-Signature=mockOpaqueValue",
        "/a?%2574oken=mockOpaqueValue",
        "/download/authkey=mockOpaqueValue/file",
        "/temporary/mockOpaqueValue",
        "/view;jsessionid=zx8/cover",
        "/view%253Bx%253Dzx8/cover",
        "/view%3Bs%3Dzx8",
        "/view/z=zx8/cover",
        "/view;zx8",
        "/view/jsessionid/zx8",
        "/view/%2573id/zx8",
        "/gallery/summer%20sky/sample.jpg?v=abc123&page=2",
    ],
)
async def test_safe_redirect_citation_across_turns(tmp_path, monkeypatch, path):
    import re

    async def view(req, cancel):
        number = int(re.search(r"第1张：\s*\[网页图片 #(\d+)", context_text(req))[1])
        return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": [number]}))

    async def resend(req, cancel):
        return ModelTurn(usage={}, **choose(req.reply_image_candidates[0].number, text="fixture"))

    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(), choose(1), choose(text="fixture"), view, resend
    )
    location = "https://cdn.example" + path

    async def redirect(self, method, url, **kwargs):
        if "/page/" in url:
            return HttpResponse(status=302, headers={"Location": location}, body=b"")
        return HttpResponse(status=200, headers={}, body=picture(1))

    monkeypatch.setattr(HttpBackend, "request", redirect)
    try:
        first = await run(a)
        await run(a)
        await run(a, reply_to=first.message.ref)
        assert len(photos(c)) == 2 and len(m.requests) == 5
        assert a.ledger.rows("invocation")[0]["result"]["material"]["url"] == location
        safe = location if path.startswith("/gallery/") else "cdn.example"
        for req in m.requests[1:]:
            assert safe in context_text(req)
        assert f"发现于 {safe}）" in context_text(m.requests[-1])
        for exposed in (*m.requests, c.sent, a.ledger.rows("audit")):
            assert "mockOpaqueValue" not in str(exposed)
            assert "zx8" not in str(exposed)
    finally:
        await finish(a)


async def test_interleaved_search_summaries_keep_authorized_pages(tmp_path, monkeypatch):
    from clytie.sdk.types import ToolResult

    other = tool_round("search_web", {"query": "fictional two"})
    other["tool_calls"][0]["call_id"] = "another-call"
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(1),
        tool_round("search_web", {"query": "fictional one"}),
        read_page(5),
        other,
        choose(),
    )

    async def lookup(plan, inv, cancel):
        return ToolResult(
            status="ok",
            data={},
            content="fixture",
            call_id="fixture",
            material=dict(
                title="fixture",
                text="fixture",
                sources=[{"url": "https://index.example/a", "title": "fixture"}],
            ),
        )

    search = next(
        r.implementation for r in a.host.registrations(a.cid, "tool") if r.key == "search_web"
    )
    monkeypatch.setattr(search, "execute", lookup)
    try:
        await run(a)
        await run(a)
        text = context_text(m.requests[-1])
        assert text.count("1 个来源：index.example") == 2
        for n in (1, 5):
            assert f"发现图片的来源：https://fixture.example/page/{n}" in text
        a.config["web_image_sharing"] = {}
        await run(a)
        assert "发现图片的来源：" not in context_text(m.requests[-1])
    finally:
        await finish(a)


@pytest.mark.parametrize("when", ["view", "submit", "retry"])
async def test_expired_picture_never_submitted(tmp_path, monkeypatch, when):
    import re

    def expire():
        a.clock.advance(2)

    async def view(req, cancel):
        number = int(re.search(r"第1张：\s*\[网页图片 #(\d+)", context_text(req))[1])
        if when == "view":
            expire()
        return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": [number]}))

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(1), view, choose(1))
    a.config["ledger"] = {"content_retention_days": 1}
    try:
        source = await run(a)
        original = a.ledger.rows("invocation")[0]
        assert len(photos(c)) == 1
        a.clock.advance(24 * 3600 - 1)
        audit = a._audit_image_numbers

        def after_pick(trace, numbers):
            audit(trace, numbers)
            if when == "submit":
                with a.ledger.transaction():
                    original["result"] = None
                    a.ledger.put("invocation", original["invocation_id"], original)

        monkeypatch.setattr(a, "_audit_image_numbers", after_pick)
        invoke = a._invoke_model

        async def replay(method, *args, **kwargs):
            if (
                when == "retry"
                and method == "generate"
                and any(p.type == "image" for msg in args[0].messages for p in msg.parts)
            ):
                await invoke(method, *args, **kwargs)
                assert m.requests[-1].reply_image_candidates
                expire()
            return await invoke(method, *args, **kwargs)

        monkeypatch.setattr(a, "_invoke_model", replay)
        await run(a, reply_to=source.message.ref)
        assert len(m.requests) == (5 if when == "retry" else 4)
        last = m.requests[-1]
        if when == "view":
            assert "图片编号无效" in context_text(last)
        assert not last.reply_image_candidates
        assert not any(p.type == "image" for msg in last.messages for p in msg.parts)
        assert len(photos(c)) == 1
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "stage,delay",
    [
        ("ack", 11),
        ("reaction", 10),
        ("storage", 11),
        ("permission", 10),
        ("dispatch", 10),
        ("ack", 1),
    ],
)
async def test_image_task_deadline_before_plugin_start(tmp_path, monkeypatch, stage, delay):
    from clytie.agent.web_sharing import Sharing

    turn = read_page(image_task=True)
    turn["text"] = "fictional acceptance"
    a, c, m = await setup(
        tmp_path, monkeypatch, turn, choose(1), tasks={"default_deadline_seconds": 10}
    )
    observed = []

    def wait():
        if not observed:
            observed.append(True)
            a.clock.advance(delay)

    if stage == "ack":
        features = c.features()
        c.features = lambda: features.model_copy(update={"supports_react": False})
        send = c.send

        async def slow(intent, cancel):
            wait()
            return await send(intent, cancel)

        c.send = slow
    elif stage == "reaction":
        request = a.kernel.reactions.request

        async def slow(trace, phase, **kwargs):
            if phase == "running":
                wait()
            return await request(trace, phase, **kwargs)

        monkeypatch.setattr(a.kernel.reactions, "request", slow)
    elif stage == "storage":
        start = a.ledger.start_invocation

        def slow(key):
            result = start(key)
            wait()
            return result

        monkeypatch.setattr(a.ledger, "start_invocation", slow)
    elif stage == "permission":
        admitted = Sharing.admitted

        async def slow(scope):
            if a.ledger.rows("invocation"):
                wait()
            return await admitted(scope)

        monkeypatch.setattr(Sharing, "admitted", slow)
    else:
        invoke = a.host._invoke

        async def slow(runtime, reg, point, args, method, *rest):
            if point == "tool" and method == "execute":
                wait()
            return await invoke(runtime, reg, point, args, method, *rest)

        monkeypatch.setattr(a.host, "_invoke", slow)
    try:
        await run(a)
        assert observed
        assert len(m.downloads) == (3 if delay < 10 else 0)
        assert bool(photos(c)) == (delay < 10)
        assert a.ledger.rows("record")[0]["cancelled"] == (delay >= 10)
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "mode",
    [
        "cooperate",
        "ignore",
        "search",
        "rejected",
        "images",
        "exception",
        "record",
        "external",
        "total",
        "unresponsive",
    ],
)
async def test_scoped_image_timeout_and_late_metadata(tmp_path, monkeypatch, mode):
    from clytie.agent.service import Capability
    from clytie.plugin_host.material_images import HostedToolResult
    from clytie.sdk.types import ToolResult

    start = asyncio.Event()
    search = mode == "search"
    initial = (
        tool_round("search_web", {"query": "fictional", "image_task": True})
        if search
        else read_page(image_task=True)
    )
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        initial,
        read_page(4),
        choose(1),
        tasks={
            "default_deadline_seconds": {"record": 38, "total": 10, "unresponsive": 10}.get(
                mode, 90
            )
        },
    )
    execute = a.kernel.execute

    async def timed(*args, **kwargs):
        kwargs["timeout_s"] = 35
        return await execute(*args, **kwargs)

    monkeypatch.setattr(a.kernel, "execute", timed)
    original = Capability.execute
    reasons = []

    async def stall(self, plan, inv, cancel):
        if start.is_set():
            return await original(self, plan, inv, cancel)
        start.set()
        try:
            if mode in {"ignore", "record", "external", "unresponsive"}:
                await asyncio.Event().wait()
            else:
                await cancel.wait()
                await a.clock.sleep(1)
        except asyncio.CancelledError:
            reasons.append(("forced", cancel.reason))
        else:
            reasons.append(("cooperative", cancel.reason))
        if mode == "exception":
            raise RuntimeError("lateMarker")
        url = "https://fixture.example/a?signature=lateMarker"
        material = dict(title="fixture", text="lateMarker-material")
        if search:
            material["sources"] = [dict(url=url, title="fixture")]
        else:
            material["url"] = url
        if mode == "images":
            from clytie.sdk.types import AssetRef

            ref = AssetRef(asset_id="a" * 64, media_type="image/png", size=10, origin="fixture")
            material["images"] = [ref]
        data = dict(
            status="ok",
            call_id="fixture",
            content="lateMarker-content",
            data={"value": "lateMarker-data"},
            material=material,
        )
        if mode == "rejected":
            return HostedToolResult(
                **data, rejected_images=1, first_frames=[], source_image_bytes=2
            )
        return ToolResult(**data)

    monkeypatch.setattr(Capability, "execute", stall)
    try:
        trace = await a.receive(event(a))
        await wait_for_call(a, start)
        if mode in {"total", "unresponsive"}:
            await a.clock.advance_and_drain(10)
            assert not reasons and a.kernel.tokens[trace].cancelled
            await a.clock.advance_and_drain(1)
            if mode == "total":
                assert reasons == [("cooperative", "deadline")]
            else:
                assert not reasons
                await a.clock.advance_and_drain(4)
        else:
            await a.clock.advance_and_drain(35)
            if mode in {"record", "external"}:
                await a.clock.advance_and_drain(3)
                if mode == "external":
                    a.kernel.tokens[trace].cancel("cancelled")
                    await a.clock.drain(100)
                assert a.kernel.tokens[trace].cancelled and not reasons
                await a.clock.advance_and_drain(2)
            else:
                await a.clock.advance_and_drain(5)
        await a.drain()
        await a.clock.drain(100)
        assert reasons == [
            (
                "forced"
                if mode in {"ignore", "record", "external", "unresponsive"}
                else "cooperative",
                "deadline",
            )
        ]
        ended = mode in {"record", "external", "total", "unresponsive"}
        row = a.ledger.rows("invocation")[0]
        assert not row.get("web_images_shareable") and row["status"] == (
            "cancelled" if ended else "error"
        )
        assert len(photos(c)) == int(not ended)
        assert len(m.requests) == (1 if ended else 3)
        assert "lateMarker" not in str((m.requests, c.sent, a.ledger.rows("audit"), row))
        late = [r["content"] for r in a.ledger.rows("audit") if r["kind"] == "late_result"]
        assert late == ([] if mode == "exception" else [{"status": "ok", "assets": []}])
    finally:
        await finish(a)


async def test_departed_requester_does_not_grant_or_block_current_member(tmp_path, monkeypatch):
    import re

    async def view(req, cancel):
        number = int(re.search(r"第1张：\s*\[网页图片 #(\d+)", context_text(req))[1])
        return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": [number]}))

    async def select(req, cancel):
        return ModelTurn(usage={}, **choose(req.reply_image_candidates[0].number))

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(2), view, select)
    try:
        source = group(a, "member", actor="former_member")
        await a.receive(source)
        await a.drain()
        assert len(photos(c)) == 1
        original = a.admission.checked_reason

        async def current(conversation, actor, *args, **kwargs):
            if actor and actor.actor_id == "former_member":
                return "not_registered"
            return await original(conversation, actor, *args, **kwargs)

        monkeypatch.setattr(a.admission, "checked_reason", current)
        assert await current(source.conversation, source.message.sender)
        a.clock.advance(26 * 3600)
        await a.receive(group(a, "member", actor="new_member", reply_to=source.message.ref))
        await a.drain()
        assert len(m.requests) == 4
        assert photos(c) == [photos(c)[0]] * 2
    finally:
        await finish(a)


@pytest.mark.parametrize("mode", ["deny", "stop", "restart", "decline"])
async def test_web_delivery_blocked_before_sending(tmp_path, monkeypatch, mode):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(image_task=mode != "decline"),
        choose() if mode == "decline" else choose(1),
    )
    delivery = a.kernel.delivery
    original = delivery._deliver

    async def block(lane, trace, finalization, ack):
        if not ack:
            if mode == "deny":
                a.config["web_image_sharing"] = {}
            elif mode == "stop":
                delivery.session_ending = True
            elif mode == "restart":
                a.ledger.restart()
        return await original(lane, trace, finalization, ack)

    monkeypatch.setattr(delivery, "_deliver", block)
    try:
        trace = await a.receive(group(a))
        await a.drain()
        assert m.requests[-1].reply_image_candidates
        assert not c.sent
        if mode == "decline":
            assert any(r["kind"] == "reply.declined" for r in a.ledger.rows("audit"))
        else:
            rows = [r for r in a.ledger.intents(trace) if not r.get("status_reaction")]
            assert len(rows) == 2 and all(r["status"] == "failed" for r in rows)
            if mode == "restart":
                assert a.ledger.restart() == []
                assert not c.sent and len(m.requests) == 2
    finally:
        delivery.session_ending = False
        await finish(a)


async def test_proactive_retained_picture_superseded_by_owner(tmp_path, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold(req, cancel):
        entered.set()
        await release.wait()
        return ModelTurn(usage={}, **choose(1))

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        choose(text="fixture"),
        tool_round("core_view_image", {"numbers": [1]}),
        hold,
        proactive={"tools": {"read_url": {"daily": 2}}},
    )
    try:
        await run(a)
        proposal = await a.submit("owner_private", topic="fixture", reason="fixture", tools=True)
        await wait_for_call(a, entered)
        assert m.requests[-1].reply_image_candidates
        await a.receive(event(a))
        release.set()
        await a.drain()
        assert a.ledger.get("record", proposal.trace_id)["proactive_result"] == "superseded"
        assert not photos(c) and not a.ledger.intents(proposal.trace_id)
    finally:
        release.set()
        await finish(a)


async def test_web_picture_groups_share_conversation_send_order(tmp_path, monkeypatch):
    a, c, m = await setup(
        tmp_path, monkeypatch, read_page(image_task=True), choose(2, 1), choose(text="other reply")
    )
    features = c.features()
    c.features = lambda: features.model_copy(update={"max_images_per_message": 1})
    entered = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()
    send = c.send
    delivery = a.kernel.delivery
    original = delivery._deliver

    async def gated(intent, cancel):
        if not entered.is_set() and intent.parts[0].type == "image":
            entered.set()
            await release.wait()
        return await send(intent, cancel)

    async def observe(lane, trace, finalization, ack):
        if entered.is_set():
            waiting.set()
        return await original(lane, trace, finalization, ack)

    monkeypatch.setattr(delivery, "_deliver", observe)
    c.send = gated
    try:
        first = await a.receive(event(a))
        await wait_for_call(a, entered)
        other = await a.receive(event(a))
        await a.clock.drain(600)
        assert waiting.is_set() and not c.sent
        release.set()
        await a.drain()
        assert [i.trace_id for i in c.sent] == [first, first, first, other]
        rows = [r for r in a.ledger.intents(first) if r.get("web_image_sources")]
        assert [r["web_image_sources"][0]["source_offset"] for r in rows] == [1, 0]
        assert all(r["attempts"] == 1 and r["status"] == "sent" for r in rows)
    finally:
        release.set()
        await finish(a)


async def test_fallback_rebuilds_read_grants_and_positions(tmp_path, monkeypatch):
    from clytie.agent.routing import error

    observed = []

    async def fail(req, cancel):
        assert len(req.reply_image_candidates) == 4
        first = a.ledger.rows("invocation")[0]
        with a.ledger.transaction():
            first["result"] = None
            a.ledger.put("invocation", first["invocation_id"], first)
        return error("transient")

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        read_page(4),
        fail,
        formats=("GIF", False),
        model_outage={"enabled": False},
    )
    a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
    a.routing.chain("chat")
    a.routing.image_replies.add(a.routing.chains["model"][1][0])

    async def fallback(req, cancel):
        refs = [p.asset for msg in m.requests[-1].messages for p in msg.parts if p.type == "image"]
        reader = a.host.asset_store.bind(a.cid, "fallback")
        with pytest.raises(KeyError):
            await reader.read(refs[0].asset_id)
        assert await reader.read(refs[2].asset_id)
        assert [p.asset for msg in req.messages for p in msg.parts if p.type == "image"] == refs[2:]
        observed.extend((x.number, x.image_index) for x in req.reply_image_candidates)
        return ModelTurn(usage={}, **choose(3))

    await register_picture_fallback(a, tmp_path, monkeypatch, fallback)
    try:
        await run(a)
        assert observed == [(3, 1), (4, 2)]
        assert len(photos(c)) == 1
        assert (
            photos(c)[0]
            == [p.asset for msg in m.requests[-1].messages for p in msg.parts if p.type == "image"][
                2
            ]
        )
    finally:
        await finish(a)


async def test_only_same_conversation_web_supplements_are_candidates(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from clytie.agent.image_context import web_message, web_slots
    from clytie.agent.web_sharing import Sharing
    from clytie.sdk.types import AssetRef, ChatMessage, ImagePart

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), choose(text="fixture"))

    async def read(fn, *args):
        return fn(*args)

    try:
        incoming = await run(a)
        inv = a.ledger.rows("invocation")[0]
        ref = AssetRef.model_validate(inv["result"]["material"]["images"][0])
        slots = web_slots(inv["invocation_id"], "fixture.example", [ref], [])
        images = SimpleNamespace(attached={slots[0].key}, numbers={slots[0].key: 7})
        page = web_message(slots, images, remind=False)
        other = [
            ChatMessage(
                role="user", parts=[ImagePart(asset=ref.model_copy(update={"origin": kind}))]
            )
            for kind in ("forward", "appearance", "product")
        ]
        request = m.requests[-1].model_copy(
            update={"messages": [*other, page], "reply_image_candidates": []}
        )
        for conv in (incoming.conversation, group(a).conversation):
            scope = Sharing(a, conv, incoming.message.sender)
            snapshot = SimpleNamespace(
                web_messages={id(page): slots}, delivery_message=None, images=images, sharing=scope
            )
            from contextlib import ExitStack

            evidence = await scope.prepare_images(snapshot, SimpleNamespace(read=read))
            with ExitStack() as stack:
                safe = scope.prepare_request(snapshot, request, evidence, stack)
            if conv.kind == "private":
                assert [(x.number, x.image_index) for x in safe.reply_image_candidates] == [(7, 4)]
            else:
                assert not safe.reply_image_candidates
                assert not any(p.type == "image" for p in safe.messages[-1].parts)
    finally:
        await finish(a)


@pytest.mark.parametrize("target", ["request", "receipt", "history"])
@pytest.mark.parametrize("when", ["expired", "cleared", "submitted", "other_position"])
async def test_outgoing_web_position_still_requires_live_source(
    tmp_path, monkeypatch, target, when
):
    import re

    async def last(req, cancel):
        a.clock.advance(5)
        return ModelTurn(usage={}, **choose(1))

    async def view(req, cancel):
        match = re.search(r"\[你发的图片 #(\d+)", context_text(req))
        assert match
        return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": [int(match[1])]}))

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        last,
        view,
        choose(text="fixture"),
        formats=("GIF", False),
    )
    a.config["ledger"] = {"content_retention_days": 1}
    try:
        first = await run(a)
        intent = c.sent[-1]
        asset = photos(c)[0]
        ref = first.message.ref
        if target == "history":
            ref = None
        elif target == "receipt":
            ref = ref.model_copy(update={"platform_message_id": "out-" + intent.intent_id})
        if when == "other_position":
            # An independent second page delivers the same bytes.
            m.turns.insert(0, read_page())

            async def another(req, cancel):
                return ModelTurn(usage={}, **choose(req.reply_image_candidates[0].number))

            m.turns.insert(1, another)
            await run(a)
            assert photos(c) == [asset, asset]
        a.clock.advance(24 * 3600 - (6 if when == "submitted" else 5))
        if when == "cleared":
            a.ledger.expire_content(1)
        audit = a._audit_image_numbers

        def after(trace, numbers):
            audit(trace, numbers)
            if when == "submitted":
                a.clock.advance(2)

        monkeypatch.setattr(a, "_audit_image_numbers", after)
        grants = []
        from clytie.assets import store

        grant = store.model_image_access

        def observe(cid, pid, refs, **kw):
            grants.extend(refs)
            return grant(cid, pid, refs, **kw)

        monkeypatch.setattr(store, "model_image_access", observe)
        await run(a, reply_to=ref)
        assert len(m.requests) == (6 if when == "other_position" else 4)
        req = m.requests[-1]
        assert not [p for msg in req.messages for p in msg.parts if p.type == "image"]
        assert not grants and not req.reply_image_candidates
        assert "已失效" in context_text(req)
        row = a.ledger.get("intent", intent.intent_id)
        assert row["status"] == "sent" and row["parts"]
        if when == "other_position":
            numbers = re.findall(r"\[你发的图片 #(\d+)，可用", context_text(req))
            assert len(set(numbers)) == 1
            m.turns.append(tool_round("core_view_image", {"numbers": [int(numbers[0])]}))
            await run(a)
            assert grants == [asset] and not m.requests[-1].reply_image_candidates
    finally:
        await finish(a)


@pytest.mark.parametrize("stage", ["marked", "plain", "retry", "fallback", "reading"])
async def test_admission_loss_stops_web_work_before_next_effect(tmp_path, monkeypatch, stage):
    from clytie.agent.routing import error
    from clytie.agent.service import Capability
    from clytie.assets import store

    membership = []
    allowed = True

    def leave():
        nonlocal allowed
        allowed = False
        a.admission.invalidate("fake", "test_group")

    async def member(*args):
        membership.append(allowed)
        return allowed

    async def fail(req, cancel):
        assert req.reply_image_candidates and any(
            p.type == "image" for msg in req.messages for p in msg.parts
        )
        leave()
        return error("transient")

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(**({"image_task": True} if stage == "marked" else {})),
        fail if stage in ("retry", "fallback") else choose(text="fixture"),
        formats=("GIF", False),
        model_outage={"retry_backoff_seconds": [0] if stage == "retry" else []},
    )
    a.admission.mode = "owner_present"
    a.admission.conversations.pop("test_group")
    a.admission.channels["fake"] = c
    features = c.features().model_copy(update={"supports_membership": True})
    c.features = lambda: features
    c.is_member = member
    original = Capability.execute

    async def execute(self, *args):
        if stage in ("plain", "marked"):
            leave()
        elif stage == "reading":
            a.config["web_image_sharing"] = {}
        return await original(self, *args)

    monkeypatch.setattr(Capability, "execute", execute)
    a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
    a.routing.chain("chat")
    attempts = []
    invoke = a.host.invoke

    async def fallback(cid, pid, point, key, *args, **kwargs):
        if point == "model":
            attempts.append(pid)
            return ModelTurn(usage={}, **choose(text="fixture"))
        return await invoke(cid, pid, point, key, *args, **kwargs)

    monkeypatch.setattr(a.host, "invoke", fallback)
    grants = []
    access = store.model_image_access

    def model_access(cid, pid, refs, **kw):
        if not allowed:
            grants.extend(refs)
        return access(cid, pid, refs, **kw)

    monkeypatch.setattr(store, "model_image_access", model_access)
    try:
        await a.receive(group(a))
        await a.drain()
        if stage == "reading":
            assert len(m.downloads) == 3 and len(m.requests) == 2 and c.sent
            assert not m.requests[-1].reply_image_candidates
            assert any(p.type == "image" for msg in m.requests[-1].messages for p in msg.parts)
        else:
            assert membership == [True, False]
            assert not attempts and not grants and not c.sent
            assert len(m.downloads) == (0 if stage in ("plain", "marked") else 3)
            assert len(m.requests) == (1 if stage in ("plain", "marked") else 2)
            assert not a.model_outage.status()
    finally:
        await finish(a)


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "stop",
        "deadline",
        "cancel",
        "admission",
        "stop_in_admission",
        "deadline_in_read",
        "expiry_in_read",
        "revoke_in_read",
        "expiry",
        "revoke",
    ],
)
async def test_final_web_gate_precedes_grant_and_send(tmp_path, monkeypatch, mode, retry):
    from clytie.agent.web_sharing import Selection
    from clytie.sdk.types import Receipt

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(image_task=True),
        choose(1),
        tasks={"default_deadline_seconds": 10},
    )
    delivery = a.kernel.delivery
    delivery.backoff = [0]
    a.config["ledger"] = {"content_retention_days": 1}
    verify = Selection.allow_send
    grant = Selection.grant
    send = c.send
    grants = []
    calls = []
    gates = []
    admitted = a.admission.allows_delivery_checked

    async def check(intent, inbound):
        result = await admitted(intent, inbound)
        if len(gates) > int(retry) and mode in {"expiry", "revoke"}:
            assert result
            await a.clock.drain(1)
            if mode == "expiry":
                a.clock.advance(1)
            else:
                a.config["web_image_sharing"] = {}
        if mode == "stop_in_admission" and len(gates) > int(retry):
            await a.clock.drain(1)
            delivery.session_ending = True
        return result

    monkeypatch.setattr(a.admission, "allows_delivery_checked", check)

    if mode in {"expiry", "expiry_in_read"}:
        from clytie.agent.web_sharing import Sharing

        # Age the material before selection binds its exact provenance. Only
        # the clock should change between that selection and the send gate.
        prepare = Sharing.prepare_images

        async def expiring(scope, snapshot, owner):
            if snapshot.web_messages:
                near_expiry(a)
            return await prepare(scope, snapshot, owner)

        monkeypatch.setattr(Sharing, "prepare_images", expiring)

    async def change(self, intent, finalization):
        ok = await verify(self, intent, finalization)
        if ok and intent.intent_id in self.sources:
            gates.append(intent.intent_id)
            if len(gates) > int(retry):
                if mode == "stop":
                    delivery.session_ending = True
                elif mode == "deadline":
                    a.clock.advance(10)
                elif mode == "cancel":
                    row = a.ledger.get("record", intent.trace_id)
                    row["cancelled"] = True
                    with a.ledger.transaction():
                        a.ledger.put("record", intent.trace_id, row)
                elif mode == "admission":
                    a.admission.conversations.pop("test_group")
                elif mode in {"deadline_in_read", "expiry_in_read", "revoke_in_read"}:
                    read = finalization.read

                    async def delayed(fn, *args, **kw):
                        result = await read(fn, *args, **kw)
                        if fn == self.delivery_state and args == (intent.trace_id,):
                            if mode == "revoke_in_read":
                                a.config["web_image_sharing"] = {}
                            else:
                                a.clock.advance(10 if mode == "deadline_in_read" else 1)
                        return result

                    monkeypatch.setattr(finalization, "read", delayed)
        return ok

    def observe(self, intent, token):
        grants.append(intent.intent_id)
        return grant(self, intent, token)

    async def platform(intent, token):
        if intent.parts[0].type == "image":
            calls.append(intent.intent_id)
            if retry and len(calls) == 1:
                return Receipt(
                    intent_id=intent.intent_id,
                    status="failed",
                    error={"code": "transient", "message": ""},
                    at=a.clock.now(),
                )
        return await send(intent, token)

    monkeypatch.setattr(Selection, "allow_send", change)
    monkeypatch.setattr(Selection, "grant", observe)
    c.send = platform
    try:
        trace = await a.receive(group(a))
        await a.drain()
        assert len(gates) == 1 + int(retry)
        assert grants == calls and len(grants) == int(retry) + int(mode == "ok")
        rows = [r for r in a.ledger.intents(trace) if not r.get("status_reaction")]
        assert len(rows) == 2
        assert all(r["status"] == ("sent" if mode == "ok" else "failed") for r in rows)
        assert len(c.sent) == (2 if mode == "ok" else 0)
    finally:
        delivery.session_ending = False
        await finish(a)


@pytest.mark.parametrize("backend", ["single", "resident", "retained"])
@pytest.mark.parametrize("padding", [0, 19, 20])
async def test_cli_refusal_after_cropping_stops_real_route(tmp_path, monkeypatch, backend, padding):
    """Run the SDK adapter through the chat router with a scripted process."""
    import json
    import runpy
    import sys
    from pathlib import Path

    from clytie.sdk.types import ChatMessage, ImagePart, ProcessResult

    root = Path(__file__).resolve().parents[1] / "plugins" / "cli-model"
    monkeypatch.setitem(sys.modules, "resident_fixture", None)
    fixture = runpy.run_path(str(root / "tests" / "test_resident.py"))
    ctx = await fixture["context"](tmp_path / "offline", sessions=backend == "retained")
    module = sys.modules[fixture["SPEC"].name + ".model"]
    if backend == "single":
        adapter = module.Model(
            ctx,
            fixture["resolved"](resident=False),
            "test",
            "fictional",
            "low",
            asyncio.Semaphore(1),
        )
        adapter.blocked = None

        async def launch(*args, **kwargs):
            events = [
                {"type": "turn.started"},
                {"type": "refusal"},
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": json.dumps({"result": {"type": "reply", "text": "fixture claim"}}),
                    },
                },
                {"type": "turn.completed"},
            ]
            return ProcessResult(
                stdout="\n".join(map(json.dumps, events)).encode(),
                stderr=b"",
                returncode=0,
                truncated=False,
            ), None

        monkeypatch.setattr(module, "launch", launch)
    else:
        plugin = await fixture["boot"](ctx)
        adapter = plugin.backend
        ctx.subprocess.servers[0].mode = "refused_rpc"

    outcomes = []

    async def refuse(req, cancel):
        refs = [p.asset for msg in req.messages for p in msg.parts if p.type == "image"]
        assert len(req.reply_image_candidates) == len(refs) == 2
        parts = []
        for index in range(2 + padding):
            ref = await ctx.asset_writer.put(picture(index + 1), "image/png", "fixture")
            parts.append(ImagePart(asset=ref))
        trial = fixture["chat"](
            ctx,
            ChatMessage(role="user", parts=parts),
            reply_image_candidates=req.reply_image_candidates,
        )
        result = await adapter.generate(trial, cancel)
        outcomes.append(result.error.code if result.error else result.finish)
        return result

    a, c, m = await setup(tmp_path, monkeypatch, read_page(), refuse)
    a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
    a.routing.chain("chat")
    invoke = a.host.invoke
    fallback_calls = []

    async def fallback(cid, pid, point, key, *args, **kwargs):
        if point == "model":
            fallback_calls.append(pid)
            return ModelTurn(usage={}, **choose(text="fixture claim"))
        return await invoke(cid, pid, point, key, *args, **kwargs)

    monkeypatch.setattr(a.host, "invoke", fallback)
    try:
        await run(a)
        assert outcomes == ["invalid_response"]
        assert fixture["logged"](ctx)["images"] == min(20, 2 + padding)
        assert len(m.requests) == 2 and not fallback_calls and not a.model_outage.status()
        assert not photos(c) and "fixture claim" not in str(c.sent)
        assert len(a.ledger.rows("invocation")) == 1
    finally:
        await finish(a)
        if backend != "single":
            await plugin.stop()


def near_expiry(agent):
    from datetime import timedelta

    row = agent.ledger.rows("invocation")[0]
    row["finished_at"] = (agent.clock.now() - timedelta(days=1) + timedelta(seconds=1)).isoformat()
    with agent.ledger.transaction():
        agent.ledger.put("invocation", row["invocation_id"], row)


@pytest.mark.parametrize("source", ["material", "receipt"])
@pytest.mark.parametrize("attempt", ["first", "retry", "fallback"])
@pytest.mark.parametrize("change", ["expire", "expire_in_read", "disable", "valid"])
async def test_web_model_access_after_admission(tmp_path, monkeypatch, source, attempt, change):
    import re

    from clytie.agent.routing import error
    from clytie.agent.web_sharing import Sharing
    from clytie.assets import store

    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(3),
        choose(1),
        formats=("GIF", False),
        model_outage={"retry_backoff_seconds": [0] if attempt == "retry" else []},
    )
    a.config["ledger"] = {"content_retention_days": 1}
    if attempt == "fallback":
        a.config["model"]["fallbacks"] = [dict(plugin="fallback", config={})]
        a.routing.chain("chat")
        a.routing.image_replies.add(a.routing.chains["model"][1][0])
    try:
        original = await run(a)
        (asset,) = photos(c)
        near_expiry(a)
        picked = []
        checks = []
        grants = []
        observed = []
        admit = Sharing.admitted
        access = store.model_image_access

        async def view(req, cancel):
            pattern = (
                r"\[你发的图片 #(\d+)" if source == "receipt" else r"第1张：\s*\[网页图片 #(\d+)"
            )
            number = int(re.search(pattern, context_text(req))[1])
            picked.append(number)
            return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": [number]}))

        async def admission(scope):
            result = await admit(scope)
            if picked:
                checks.append(result)
                if len(checks) == (1 if attempt == "first" else 2):
                    await a.clock.drain(1)
                    if change == "expire":
                        a.clock.advance(1)
                    elif change == "disable":
                        a.config["web_image_sharing"] = {}
            return result

        def grant(cid, pid, refs, **kwargs):
            if picked:
                grants.append((pid, refs))
            return access(cid, pid, refs, **kwargs)

        async def observe(req, cancel):
            pid, _ = grants[-1]
            reader = a.host.asset_store.bind(a.cid, pid)
            try:
                data = await reader.read(asset.asset_id)
            except KeyError:
                data = None
            observed.append((req, data))
            if attempt != "first" and len(observed) == 1:
                return error("transient")
            return ModelTurn(usage={}, **choose(text="fixture"))

        from clytie.kernel.delivery import OwnedFinalization

        read = OwnedFinalization.read

        async def delayed(owner, fn, *args, **kwargs):
            value = await read(owner, fn, *args, **kwargs)
            if (
                change == "expire_in_read"
                and getattr(fn, "__func__", None) is Sharing.readable
                and len(checks) == (1 if attempt == "first" else 2)
            ):
                a.clock.advance(1)
            return value

        monkeypatch.setattr(OwnedFinalization, "read", delayed)
        monkeypatch.setattr(Sharing, "admitted", admission)
        monkeypatch.setattr(store, "model_image_access", grant)
        if attempt == "fallback":
            await register_picture_fallback(a, tmp_path, monkeypatch, observe)
        m.turns.extend([view, observe, observe])
        await run(a, reply_to=original.message.ref)
        assert checks == [True] * (1 if attempt == "first" else 2)
        assert len(grants) == len(observed) == len(checks)
        assert grants[-1][0] == ("fallback" if attempt == "fallback" else "fake-model")
        for i, (request, data) in enumerate(observed):
            last = i == len(observed) - 1
            expired = last and change in {"expire", "expire_in_read"}
            refs = [p.asset for msg in request.messages for p in msg.parts if p.type == "image"]
            assert refs == grants[i][1] == ([] if expired else [asset])
            assert bool(data) is not expired
            if expired:
                assert f"网页图片 #{picked[0]}，已失效" in context_text(request)
            offer = source == "material" and (not last or change == "valid")
            assert [x.number for x in request.reply_image_candidates] == (picked if offer else [])
    finally:
        await finish(a)


@pytest.mark.parametrize("source", ["material", "receipt"])
@pytest.mark.parametrize(
    "change",
    ["expired", "lost", "unknown", "disabled", "valid", "expired_in_read", "invalidated_in_read"],
)
async def test_web_v3_access_before_any_grant(tmp_path, monkeypatch, source, change):
    import re

    from clytie.plugin_host.invocations import Frame
    from clytie.sdk.types import ToolResult

    from .test_agent_materials import ARTICLE
    from .test_tool_image_inputs import assembled, tool_turn

    a, m, caller, _ = await assembled(tmp_path)
    try:
        data = await start_web_reader(a, monkeypatch)
        enable_structured_model(a, monkeypatch)
        a.features = a.features.model_copy(update={"supports_image_reply": True})
        a.config["ledger"] = {"content_retention_days": 1}
        a.config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
        c = a.kernel.delivery.channels["fake"]
        features = c.features().model_copy(update={"supports_membership": True})
        c.features = lambda: features
        a.admission.mode = "owner_present"
        a.admission.conversations.pop("test_group")
        a.admission.channels["fake"] = c
        selected = []
        checks = []
        grants = []
        prepared = []
        prepare = caller.prepare
        grant = Frame.grant

        async def membership(*args):
            if not selected:
                return True
            checks.append(change)
            await a.clock.drain(1)
            if change == "expired":
                a.clock.advance(1)
            if change == "disabled":
                a.config["web_image_sharing"] = {}
            return {"lost": False, "unknown": None}.get(change, True)

        async def select(req, cancel):
            pattern = (
                r"\[你发的图片 #(\d+)" if source == "receipt" else r"第1张：\s*\[网页图片 #(\d+)"
            )
            selected.append(int(re.search(pattern, context_text(req))[1]))
            a.admission.invalidate("fake", "test_group")
            return ModelTurn(usage={}, **tool_turn(selected))

        async def observe(call, inv):
            prepared.append([await caller.ctx.assets.read(ref.asset_id) for ref in inv.images])
            return await prepare(call, inv)

        async def execute(plan, inv, cancel):
            return ToolResult(call_id=plan.data["call_id"], status="ok", content="ok", data={})

        def capture(frame, value):
            grants.append(value)
            return grant(frame, value)

        from clytie.agent import image_inputs

        read = image_inputs.run_sync

        async def delayed(*args, **kwargs):
            value = await read(*args, **kwargs)
            if change == "expired_in_read":
                a.clock.advance(1)
            elif change == "invalidated_in_read":
                a.admission.invalidate("fake", "test_group")
            return value

        monkeypatch.setattr(image_inputs, "run_sync", delayed)
        c.is_member = membership
        caller.prepare, caller.run_tool = observe, execute
        m.turns.extend([tool_round("read_url", {"url": ARTICLE["url"]}), choose(1), select])
        first = await run(a, scene="public_group", mention=True)
        assert len(photos(c)) == 1
        near_expiry(a)
        monkeypatch.setattr(Frame, "grant", capture)
        await run(a, scene="public_group", mention=True, reply_to=first.message.ref)
        assert selected and checks
        allowed = change in ("valid", "disabled")
        assert len(grants) == int(allowed)
        assert prepared == ([[data]] if allowed else [])
        if change in {"expired", "expired_in_read"}:
            assert f"图片 #{selected[0]} 没能加载" in context_text(m.requests[-1])
    finally:
        await finish(a)


async def register_web_models(agent, script, home, count=1):
    """Give scripted models persistent manifests so a real plugin refresh keeps image support."""
    from clytie.agent.routing import Routing

    from .host_helpers import enable
    from .test_model_routing import manifest

    configs = []
    for i in range(count):
        pid = f"picture-model-{i}"
        manifest(home, pid, requires={"sdk": ">=0.43,<1"})
        unit = dict(role="model", config=dict(variant="pictures", shared="test"))
        if i:
            unit["account"] = f"model:{i + 1}"
        configs.append(dict(plugin=pid, config={}))
        agent.host.unit_configs[agent.cid, pid] = [unit]
        await enable(agent.host, pid)
    agent.config["model"] = dict(**configs[0], fallbacks=configs[1:])
    regs = {r.key: r for r in agent.host.registrations(agent.cid, "model")}
    agent.model_registration = regs["model"]
    agent.model = agent.model_registration.implementation
    agent.model.generate = script.generate
    for reg in regs.values():
        reg.implementation.features = lambda: agent.features
    agent.routing = Routing(agent)
    agent.routing.configure()
    assert not agent.routing.disabled
    return [regs[f"model:{i + 1}"].implementation for i in range(1, count)]


async def register_picture_fallback(agent, home, monkeypatch, generate):
    from .host_helpers import enable
    from .test_model_routing import manifest

    manifest(home, "fallback", requires={"sdk": ">=0.43,<1"})
    agent.host.unit_configs[agent.cid, "fallback"] = [
        dict(role="model", account="model:2", config=dict(variant="test", shared="fixture"))
    ]
    runtime = await enable(agent.host, "fallback")
    enable_structured_model(agent, monkeypatch)
    next(r for r in runtime.registrations if r.key == "model:2").implementation.generate = generate
