"""在真实伴侣中对照网页工具的资料、委托与交付。"""

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

from clytie.agent.materials import NOTICE, RETAINED_NOTICE
from clytie.agent.policy import text_parts
from clytie.agent.service import Capability
from clytie.backup.coordination import run_sync
from clytie.plugin_host import PluginHost, invocations
from clytie.plugin_host.invocations import current_frame
from clytie.plugin_host.isolated import IsolatedPackage
from clytie.plugin_host.material_images import tool_deadline
from clytie.sdk import CancelToken
from clytie.sdk.testing.samples import sample_invocation
from clytie.sdk.types import ToolCall
from clytie.supervisor import companion

from .host_helpers import enable
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent_materials import context_text, tool_round
from .test_config import write_yaml
from .test_feed_agent import stop as reply
from .test_isolated_tools import check_exit, delivered, script, settled, tool_message, wait_for
from .test_isolated_web import (
    BASE,
    CID,
    call,
    citations,
    compare,
    page,
    redirect,
    select_web,
    web_config,
    web_host,
)
from .test_kernel_service import Capability as LocalTool
from .test_kernel_service import new_record, setup
from .test_material_image_host import image_bytes
from .test_plugin_credentials import CREDENTIAL_FILE
from .test_storage_agent_lifecycle import echo_home, inbound, ready_runtime
from .test_task_ack import tool_turn

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")
MARKER = "fictional-marker-first"
BUDGET = 256
DEADLINE = 12


def web_home(tmp_path, *, deadline=None, max_images=None):
    home = echo_home(tmp_path)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["plugins"]["web-tools"] = web_config(max_images=max_images)
    config["context"] = {"material_budget_chars": BUDGET}
    config["tasks"] = {"max_concurrent": 1, "default_deadline_seconds": deadline or DEADLINE}
    config["tool_scopes"] = {"find_web_images": {"group": []}}
    write_yaml(path, config)
    path = home / "clytie.local.yaml"
    instance = yaml.safe_load(path.read_text(encoding="utf-8"))
    instance["credentials"] = {"search_key": {CREDENTIAL_FILE: "key.txt", "plugins": ["web-tools"]}}
    write_yaml(path, instance)
    (home / "secrets").mkdir(exist_ok=True)
    (home / "secrets/key.txt").write_text(MARKER, encoding="utf-8")
    return home


def inject_web(monkeypatch, http, *, isolated=True, max_images=None):
    if isolated:
        select_web(monkeypatch, max_images=max_images)

    def factory(root, home, *, clock, backends):
        def offline(cid, pid):
            return {**backends(cid, pid), "http": http}

        return PluginHost(root, home, clock=clock, backends=offline)

    monkeypatch.setattr(companion, "PluginHost", factory)


@asynccontextmanager
async def web_runtime(
    tmp_path, monkeypatch, http, *, isolated=True, max_images=None, home_factory=None, deadline=None
):
    with monkeypatch.context() as patch:
        inject_web(patch, http, isolated=isolated, max_images=max_images)
        async with ready_runtime(
            tmp_path,
            home_factory=home_factory
            or (lambda path: web_home(path, max_images=max_images, deadline=deadline)),
        ) as rt:
            plugin = rt.host.runtimes[rt.cid, "web-tools"].plugin
            assert isinstance(plugin, IsolatedPackage) is isolated
            yield rt
        if isolated:
            await check_exit(plugin)
        assert rt.storage_owner.status()["finalizers"] == 0


async def group_reply(rt, text):
    trace = await rt.agent.receive(inbound(rt, scene="public_group", mention=True))
    return await delivered(rt, trace, text)


@pytest.mark.parametrize("isolated", [False, True])
async def test_slow_page_allows_other_deliveries_then_keeps_both_budgets(
    tmp_path, monkeypatch, isolated
):
    entered, release = asyncio.Event(), asyncio.Event()
    body = "Fictional star chart ".ljust(33_000, "a")
    methods, contexts = [], []

    async def request(method, url, **options):
        methods.append(method)
        if method == "POST":
            return citations(published_at="2026-01-01")
        contexts.append((current_frame(rt.cid, "web-tools"), tool_deadline.get(), url, options))
        entered.set()
        await release.wait()
        return page(body.encode())

    http = SimpleNamespace(request=request)
    async with web_runtime(tmp_path, monkeypatch, http, isolated=isolated) as rt:
        model = script(
            rt,
            tool_round("read_url", {"url": BASE}),
            reply("ordinary chat"),
            tool_turn(""),
            reply("other tool done"),
            tool_round("search_web", {"query": "fictional"}),
            reply("search reply"),
            reply("page read"),
        )
        trace = await rt.agent.receive(inbound(rt))
        reading = rt.kernel.queued[trace]
        try:
            await wait_for(lambda: entered.is_set() or reading.done())
            assert entered.is_set()
            ((frame, deadline, url, options),) = contexts
            assert frame.active and frame.call.trace_id == trace
            assert frame.call.conversation.scene == "owner_private"
            assert url == BASE and options["timeout_s"] == 20
            assert deadline == rt.clock.monotonic() + 35
            chat = await group_reply(rt, "ordinary chat")
            assert chat["kind"] == "chat" and chat["model_calls"] == 1
            echo = await group_reply(rt, "other tool done")
            assert echo["tool"] == "echo" and tool_message(model.requests[-1]) == "sample"
            search = await group_reply(rt, "search reply")
            assert search["kind"] == "chat"
            if isolated:
                assert not search["content"]["invocations"] and methods == ["GET"]
                assert tool_message(model.requests[-1]) == "工具正在忙"
            else:
                assert methods == ["GET", "POST"]
                assert "Fictional report" in tool_message(model.requests[-1])
            await rt.clock.advance_and_drain(11)
            assert not reading.done() and not rt.kernel.tokens[trace].cancelled
        finally:
            release.set()
        task = await delivered(rt, trace, "page read")
        assert not frame.active
        assert task["kind"] == "chat" and task["task_id"] is None
        assert len(task["deliveries"]) == 1 and not task["deliveries"][0]["status_reaction"]
        (read,) = task["content"]["invocations"]
        result = read["result"]
        assert read["tool"] == "read_url" and result["status"] == "ok"
        retained = result["material"]
        assert retained["url"] == BASE and not retained["sources"] and not retained["images"]
        assert retained["text"] == body[: BUDGET - len("[已截断]")] + "[已截断]"
        content = result["content"]
        assert len(content) == BUDGET and content.endswith("[已截断]")
        assert body[:100] in content and content != retained["text"]
        assert tool_message(model.requests[-1]) == NOTICE + "\n" + content

        await delivered(rt, await rt.agent.receive(inbound(rt)), "fictional reply")
        followup = context_text(model.requests[-1])
        assert RETAINED_NOTICE in followup and retained["text"] in followup
        await group_reply(rt, "fictional reply")
        assert body[:100] not in context_text(model.requests[-1])
        assert methods.count("GET") == 1
        await settled(rt)


@pytest.mark.parametrize("isolated", [False, True])
async def test_candidate_search_enforces_scope_and_uses_one_background_slot(
    tmp_path, monkeypatch, isolated
):
    searching, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def request(method, url, **options):
        calls.append(method)
        assert options["headers"]["Authorization"] == "Bearer " + MARKER
        if len(calls) == 1:
            return citations(published_at="2026-01-01")
        searching.set()
        await release.wait()
        return citations(2, published_at="2026-01-01", summary="Fictional report " * 12)

    http = SimpleNamespace(request=request)
    async with web_runtime(tmp_path, monkeypatch, http, isolated=isolated) as rt:
        kernel, ledger = rt.kernel, rt.kernel.ledger
        channel = next(iter(rt.channels.values()))
        find = tool_round("find_web_images", {"query": "fictional stars"})
        model = script(
            rt,
            find,
            reply("denied"),
            find,
            tool_round("search_web", {"query": "fictional map"}),
            reply("map found"),
            reply("still here"),
            reply("pages ready"),
        )
        slots = kernel.task_slots
        try:
            refused = await group_reply(rt, "denied")
            assert "find_web_images" not in model.requests[0].callable_tools
            assert tool_message(model.requests[1]) == "对方没有使用这个能力的权限"
            assert not refused["content"]["invocations"] and not calls
            slots.request("occupied", None)
            trace = await rt.agent.receive(inbound(rt))
            await wait_for(
                lambda: (
                    (trace in slots.pending and channel.sent[-1].trace_id == trace)
                    or trace not in kernel.queued
                )
            )
            assert trace in slots.pending
            assert "find_web_images" in model.requests[2].callable_tools
            assert channel.sent[-1].emoji == kernel.reactions.emojis["accepted"]
            await rt.clock.advance_and_drain(DEADLINE + 1)
            queued = await run_sync(ledger, ledger.get, "record", trace)
            assert queued["kind"] == "task" and queued["task_id"]
            assert queued["deadline"] is None and not calls
            # 排队不占包内的执行位置，同一会话可以直接查资料。
            quick = await delivered(rt, await rt.agent.receive(inbound(rt)), "map found")
            assert quick["kind"] == "chat" and quick["task_id"] is None
            (lookup,) = quick["content"]["invocations"]
            assert lookup["tool"] == "search_web" and lookup["result"]["status"] == "ok"
            assert calls == ["POST"] and trace in slots.pending
            slots.release("occupied")
            await wait_for(lambda: searching.is_set() or trace not in kernel.queued)
            assert searching.is_set()
            running = await run_sync(ledger, ledger.get, "record", trace)
            assert running["deadline"] == (rt.clock.now() + timedelta(seconds=DEADLINE)).isoformat()
            assert slots.running == {trace} and "owner_private" not in kernel.queue.running
            await wait_for(lambda: channel.sent[-1].emoji == kernel.reactions.emojis["running"])
            await delivered(rt, await rt.agent.receive(inbound(rt)), "still here")
            assert slots.running == {trace}
        finally:
            slots.release("occupied")
            release.set()

        await settled(rt)
        task = await delivered(rt, trace, "pages ready")
        assert task["task_id"] == queued["task_id"] and task["tool"] == "find_web_images"
        assert calls == ["POST", "POST"] and not task["asset_ids"]
        (search,) = task["content"]["invocations"]
        result = search["result"]
        material = result["material"]
        assert result["status"] == "ok" and not material["url"] and not material["images"]
        assert [s["url"] for s in material["sources"]] == [BASE + "0", BASE + "1"]
        assert result["content"] == material["text"] and len(material["text"]) > BUDGET
        assert (
            tool_message(model.requests[-1])
            == NOTICE + "\n" + material["text"][:BUDGET] + "[已截断]"
        )
        assert not rt.host.asset_store.web_cache.root.exists()

        sent = [i for i in channel.sent if i.trace_id == trace]
        assert [i.kind for i in sent] == ["react", "react", "reply", "react"]
        assert task["task_id"] in text_parts(sent[2].parts)
        states = ["accepted", "running", "done"]
        assert [i.emoji for i in sent if i.kind == "react"] == [
            kernel.reactions.emojis[s] for s in states
        ]
        assert [d["reaction_state"] for d in task["deliveries"] if d["status_reaction"]] == states
        for intent, delivery in zip(sent, task["deliveries"], strict=True):
            (attempt,) = delivery["attempts"]
            receipt = attempt["receipt"]
            assert (
                intent.intent_id
                == delivery["intent_id"]
                == attempt["intent_id"]
                == receipt["intent_id"]
            )
            assert attempt["status"] == receipt["status"] == "sent"
            assert (
                receipt["platform_message_id"] == f"fake-message-{channel.sent.index(intent) + 1}"
            )
        assert MARKER not in str((model.requests, task, rt.host.log.entries))
        for table in ("invocation", "record", "audit", "intent", "attempt"):
            assert MARKER not in str(await run_sync(ledger, ledger.rows, table))


@pytest.mark.parametrize("point", ["tool", "model"])
async def test_task_dispatch_budget_survives_host_queue(tmp_path, monkeypatch, point):
    requests = []

    async def request(method, url, **options):
        requests.append(method)
        return citations(published_at="2026-01-01")

    async with web_runtime(
        tmp_path, monkeypatch, SimpleNamespace(request=request), isolated=False, deadline=36
    ) as rt:
        search = tool_round("find_web_images", {"query": "fictional"})
        read = tool_round("read_url", {"url": BASE + "0"})
        read["tool_calls"][0]["call_id"] = "second-page"
        model = script(rt, search, *([read] if point == "tool" else []), reply("ready"))
        dispatch = invocations.dispatch

        async def queued(host, runtime, reg, kind, args, method, *rest):
            if kind == point:
                if method == "execute" and reg.key == "read_url":
                    rt.clock.advance(35)
                if method == "generate" and len(model.requests) == 1:
                    rt.clock.advance(36)
            return await dispatch(host, runtime, reg, kind, args, method, *rest)

        monkeypatch.setattr(invocations, "dispatch", queued)
        trace = await rt.agent.receive(inbound(rt))
        await settled(rt)
        ledger = rt.kernel.ledger
        record = await run_sync(ledger, ledger.get, "record", trace)
        assert requests == ["POST"]
        if point == "tool":
            await delivered(rt, trace, "ready")
            assert "超时" in tool_message(model.requests[-1])
            assert not record["cancelled"]
        else:
            assert record["model_calls"] == 2 and len(model.requests) == 1
            assert record["exec_status"] == "cancelled"
            assert all(i["status_reaction"] for i in await run_sync(ledger, ledger.intents, trace))


def search_then_read(rt):
    search = tool_round("find_web_images", {"query": "fictional"})
    read = tool_round("read_url", {"url": BASE + "0"})
    read["tool_calls"][0]["call_id"] = "second-page"
    return script(rt, search, read, reply("ready"))


async def test_cache_write_holds_original_finalizer_after_tool_grace(tmp_path, monkeypatch):
    async def request(method, url, **options):
        if method == "POST":
            return citations(published_at="2026-01-01")
        return page(image_bytes(), "image/png")

    async with web_runtime(
        tmp_path,
        monkeypatch,
        SimpleNamespace(request=request),
        isolated=False,
        deadline=60,
        max_images=1,
    ) as rt:
        cache = rt.host.asset_store.web_cache
        writing = threading.local()
        blocked, release = threading.Event(), threading.Event()
        put, fsync = cache._put, os.fsync
        handles = []
        children = []

        def write(*args):
            writing.active = True
            try:
                return put(*args)
            finally:
                writing.active = False

        def pause(fd):
            if getattr(writing, "active", False):
                children.append(current_frame(rt.cid, "web-tools").call.cancel)
                handles.append(fd)
                blocked.set()
                assert release.wait(30)
            return fsync(fd)

        monkeypatch.setattr(cache, "_put", write)
        monkeypatch.setattr(os, "fsync", pause)
        model = search_then_read(rt)
        kernel = rt.kernel
        trace = await rt.agent.receive(inbound(rt))
        try:
            await wait_for(blocked.is_set)
            owner = kernel.finalizations[trace]
            await rt.clock.advance_and_drain(35)
            await wait_for(lambda: children[0].cancelled)
            assert children[0].reason == "deadline"
            await rt.clock.advance_and_drain(5)
            await delivered(rt, trace, "ready")
            await wait_for(lambda: not owner.leases)
            assert "超时" in tool_message(model.requests[-1])
            assert cache.io.locked() and os.fstat(handles[0]).st_size > 0
            assert not owner.released and owner.tasks
            assert rt.storage_owner.status()["finalizers"] > 1
        finally:
            release.set()
        await settled(rt)
        assert owner.released and not cache.io.locked()
        assert not list(cache.root.glob("*.pending"))


@pytest.mark.parametrize("total", [60, 36])
async def test_read_timeout_after_search_resumes_only_with_task_time_left(
    tmp_path, monkeypatch, total
):
    budgets = []
    release = asyncio.Event()
    reading = asyncio.Event()

    async def request(method, url, **options):
        budgets.append((method, tool_deadline.get() - rt.clock.monotonic()))
        if method == "POST":
            return citations(published_at="2026-01-01")
        assert options["timeout_s"] == 20
        return page(image_bytes(), "image/png")

    async with web_runtime(
        tmp_path,
        monkeypatch,
        SimpleNamespace(request=request),
        isolated=False,
        deadline=total,
        max_images=1,
    ) as rt:
        kernel, ledger = rt.kernel, rt.kernel.ledger
        cache = rt.host.asset_store.web_cache
        put = cache.put

        async def pause(*args, **kwargs):
            nonlocal child
            child = current_frame(rt.cid, "web-tools").call.cancel
            reading.set()
            await release.wait()
            return await put(*args, **kwargs)

        child = None
        monkeypatch.setattr(cache, "put", pause)
        model = search_then_read(rt)
        trace = await rt.agent.receive(inbound(rt))
        try:
            await wait_for(lambda: reading.is_set() or trace not in kernel.queued)
            assert reading.is_set() and budgets == [("POST", total), ("GET", 35)]
            parent = kernel.tokens[trace]
            deadline = rt.clock.now() + timedelta(seconds=total)
            await rt.clock.advance_and_drain(35)
            await wait_for(lambda: child.cancelled)
            assert child.reason == "deadline" and not parent.cancelled
            assert kernel.task_slots.running == {trace}
            await rt.clock.advance_and_drain(1)
        finally:
            release.set()
        await settled(rt)
        first, second = await run_sync(ledger, ledger.rows, "invocation")
        record = await run_sync(ledger, ledger.get, "record", trace)
        assert record["deadline"] == deadline.isoformat()
        assert first["tool"] == "find_web_images" and first["status"] == "ok"
        assert second["tool"] == "read_url" and second["status"] == "cancelled"
        assert second["error"]["code"] == "deadline" and not second.get("web_images")
        assert not second["result"]["material"]
        if total == 60:
            await delivered(rt, trace, "ready")
            assert not parent.cancelled and not record["cancelled"] and len(model.requests) == 3
            assert "超时" in tool_message(model.requests[-1]) == second["result"]["content"]
        else:
            assert parent.reason == "deadline" and len(model.requests) == 2
            assert record["exec_status"] == "cancelled" and record["delivery_status"] == "none"
            assert all(i["status_reaction"] for i in await run_sync(ledger, ledger.intents, trace))


async def test_read_finishes_in_grace_but_cannot_extend_prior_task_deadline(tmp_path, monkeypatch):
    async def scenario(host, request):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(*args, **kwargs):
            entered.set()
            await release.wait()
            return page(b"finished during grace")

        request.side_effect = slow
        kernel, _, clock = setup(host.home, clock=host.clock)
        kernel.reactions.enabled = False
        pending = None
        try:
            _, inv, _ = await new_record(kernel)
            trace = inv.trace_id
            first = ToolCall(tool="local", call_id="first", arguments={})
            accepted = await kernel.execute(
                trace, "local-tool", first, LocalTool(clock), inv, timeout_s=6
            )
            assert accepted.status == "ok"
            clock.advance(4)
            reg = next(
                r for r in host.registrations(inv.companion_id, "tool") if r.key == "read_url"
            )
            read = ToolCall(tool=reg.key, call_id="read", arguments={"url": BASE})
            tool = Capability(host, inv.companion_id, reg)
            pending = asyncio.create_task(
                kernel.execute(trace, reg.plugin_id, read, tool, inv, light=True, timeout_s=35)
            )
            await wait_for(lambda: entered.is_set() or pending.done())
            assert entered.is_set()
            token = kernel.tokens[trace]
            await clock.advance_and_drain(1)
            assert not pending.done() and not token.cancelled
            await clock.advance_and_drain(1)
            await wait_for(lambda: token.cancelled)
            assert token.reason == "deadline"
            release.set()
            await wait_for(pending.done)
            result = await pending
            assert result.status == "cancelled" and result.error.code == "deadline"
            assert host.is_active(inv.companion_id, reg.plugin_id)
            first, read_row = kernel.ledger.rows("invocation")
            assert first["status"] == "ok" and read_row["status"] == "cancelled"
            assert read_row["error"]["code"] == "deadline"
            request.assert_awaited_once()
            await kernel.seal(trace, "cancelled", error=read_row["error"])
            assert not kernel.task_slots.running
            return result
        finally:
            release.set()
            if pending is not None:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await kernel.bus.drain()
            kernel.ledger.close()

    await compare(tmp_path, monkeypatch, scenario)


async def test_cancel_before_redirect_keeps_sibling_probe_and_worker(tmp_path, monkeypatch):
    select_web(monkeypatch)
    targets = []
    first, second = asyncio.Event(), asyncio.Event()
    cancel_sent, redirect_sent = asyncio.Event(), asyncio.Event()

    async def request(method, url, **kwargs):
        if method == "POST":
            return citations(2)
        targets.append(url)
        if url == BASE + "0":
            await first.wait()
            return redirect("/next")
        await second.wait()
        return page(b"fictional text")

    host = web_host(tmp_path, SimpleNamespace(request=request))
    try:
        worker = (await enable(host, "web-tools")).plugin
        send = worker.process.write

        async def observe(data):
            await send(data)
            kind = json.loads(data)[1]
            if kind == "cancel":
                cancel_sent.set()
            elif kind == "response" and first.is_set():
                redirect_sent.set()

        monkeypatch.setattr(worker.process, "write", observe)
        cancel = CancelToken()
        find = ToolCall(tool="find_web_images", call_id="find", arguments={"query": "fictional"})
        pending = asyncio.create_task(
            host.execute_tool(CID, find.tool, find, sample_invocation(), cancel)
        )
        try:
            await wait_for(lambda: len(targets) == 2)
            cancel.cancel("cancelled")
            await wait_for(cancel_sent.is_set)
            # 第一条核验准备跳转时，第二条仍在等待原始请求。
            first.set()
            await wait_for(redirect_sent.is_set)
        finally:
            first.set()
            second.set()
        await wait_for(pending.done)
        assert (await pending).status == "cancelled"
        assert sorted(targets) == [BASE + "0", BASE + "1"]
        assert (await call(host, url=BASE)).material.text == "fictional text"
        assert worker.process.returncode is None and not worker.callbacks
    finally:
        await host.close()


async def test_slow_image_keeps_chat_live_and_user_cancellation_owns_cleanup(tmp_path, monkeypatch):
    import os

    from clytie.sdk.context import ServiceUnavailable

    from .test_material_image_host import image_bytes

    raw = image_bytes()
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def fetch(method, url, **options):
        calls.append((method, url))
        if url == BASE:
            return page(b'<main>Story<img src="ready"><img src="slow"></main>', "text/html")
        if url == BASE + "slow":
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()
        return page(raw, "image/png")

    http = SimpleNamespace(request=fetch)
    async with web_runtime(tmp_path, monkeypatch, http, max_images=2) as rt:
        kernel, ledger = rt.kernel, rt.kernel.ledger
        worker = rt.host.runtimes[rt.cid, "web-tools"].plugin
        pid = worker.pid
        cache = rt.host.asset_store.web_cache
        cache.maximum = len(raw)
        model = script(
            rt,
            tool_round("read_url", {"url": BASE}),
            reply("ordinary chat"),
            tool_turn(""),
            reply("other tool done"),
            tool_round("search_web", {"query": "fictional"}),
            reply("busy"),
        )
        incoming = inbound(rt)
        trace = await rt.agent.receive(incoming)
        reading = kernel.queued[trace]
        cancel = None
        try:
            await wait_for(lambda: (entered.is_set() and cache.pins) or reading.done())
            assert not reading.done() and pid != os.getpid()
            (key,) = cache.pins
            token = kernel.tokens[trace]
            lease = kernel.finalizations[trace]
            assert (await group_reply(rt, "ordinary chat"))["kind"] == "chat"
            assert (await group_reply(rt, "other tool done"))["tool"] == "echo"
            assert not (await group_reply(rt, "busy"))["content"]["invocations"]
            assert tool_message(model.requests[-1]) == "工具正在忙"
            assert worker.busy and not reading.done() and not token.cancelled

            cancel = asyncio.create_task(
                kernel.cancel(
                    rt.cid, incoming.message.sender, "owner_private", reply_to=incoming.message.ref
                )
            )
            await wait_for(lambda: cleaning.is_set() and cancel.done() and reading.done())
            assert await cancel == token.reason == "cancelled"
            # 调用已返回，底层下载仍在清理。原凭证与成功图的保护不能提前交还。
            assert lease.token in rt.storage_owner._finalizers and not lease.released
            assert worker.http_tasks and not worker.busy
            with pytest.raises(ServiceUnavailable, match="web_cache_full"):
                await cache.put(raw, "image/png", "fixture")
            assert (cache.root / key).read_bytes() == raw
        finally:
            release.set()
            if cancel:
                await asyncio.gather(cancel, return_exceptions=True)

        await settled(rt)
        assert lease.released and not cache.pins and not worker.http_tasks
        assert worker.pid == pid and worker.process.returncode is None
        assert sorted(calls) == [("GET", BASE + path) for path in ("", "ready", "slow")]
        record = await run_sync(ledger, ledger.get, "record", trace)
        assert record["cancelled"] and record["exec_status"] == "cancelled"
        rows = await run_sync(ledger, ledger.rows, "invocation")
        (read,) = [row for row in rows if row["trace_id"] == trace]
        assert read["tool"] == "read_url" and not read.get("web_images")
        assert read["status"] == read["error"]["code"] == token.reason == "cancelled"
        assert not await run_sync(ledger, ledger.intents, trace)
        assert not any(i.trace_id == trace for i in next(iter(rt.channels.values())).sent)
        assert (cache.root / key).read_bytes() == raw
        await cache.put(raw, "image/png", "fixture")
        assert not (cache.root / key).exists()
