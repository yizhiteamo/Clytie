"""原版读页工具的图片来源、并发预算和宿主核验。"""

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from clytie.agent.service import Capability
from clytie.backup.coordination import run_sync
from clytie.plugin_host.isolated import IsolatedPackage
from clytie.plugin_host.material_images import tool_deadline
from clytie.sdk.types import ToolCall

from .host_helpers import enable
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_isolated_tools import check_exit, wait_for
from .test_isolated_web import (
    BASE,
    CID,
    PAGE_LIMIT,
    call,
    compare,
    page,
    redirect,
    select_web,
    web_host,
)
from .test_kernel_service import new_record, setup
from .test_material_image_host import image_bytes
from .test_storage_kernel import owned_kernel

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


async def read_with_gates(h, *gates):
    job = asyncio.create_task(call(h, url=BASE))
    try:
        await wait_for(job.done)
        return job.result()
    finally:
        if not job.done():
            for gate in gates:
                gate.set()
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)


async def test_same_bytes_written_in_reverse_keep_both_gets(tmp_path, monkeypatch):
    raw = image_bytes()
    first, second = BASE + "cover", BASE + "story"

    async def read(h, request):
        worker = h.runtimes[CID, "web-tools"].plugin
        cache = h.asset_store.web_cache
        put, sleep = cache.put, h.clock.sleep
        both, held, written = asyncio.Event(), asyncio.Event(), asyncio.Event()
        downloads, writes = [], []
        timer_cancelled = asyncio.Event()

        async def fetch(method, url, **options):
            if url == BASE:
                return page(
                    b'<meta property="og:image" content="cover"><main>Article'
                    b'<img src="story"><img src="cover#alias"></main>',
                    "text/html",
                )
            if url == first:
                await both.wait()
            else:
                both.set()
                await held.wait()
            downloads.append(url)
            return page(raw, "application/x-earlier" if url == first else "text/plain")

        # 第一份 GET 已成功，暂缓交给插件，直到另一分支完成写入。
        if isinstance(worker, IsolatedPackage):
            send = worker.process.write

            async def delay(message):
                if b"application/x-earlier" in message:
                    held.set()
                    await written.wait()
                await send(message)

            monkeypatch.setattr(worker.process, "write", delay)

        async def record(*args):
            # 进程内没有传输，在缓存入口排定相同的写入顺序。
            if not isinstance(worker, IsolatedPackage) and not held.is_set():
                held.set()
                await written.wait()
            ref = await put(*args)
            writes.append(ref)
            written.set()
            return ref

        async def watch(seconds):
            try:
                await sleep(seconds)
            except asyncio.CancelledError:
                if seconds == 15:
                    timer_cancelled.set()
                raise

        request.side_effect = fetch
        monkeypatch.setattr(cache, "put", record)
        monkeypatch.setattr(h.clock, "sleep", watch)
        result = await read_with_gates(h, both, held, written)
        assert downloads == [first, second] and request.await_count == 3
        assert result.status == "ok" and result.material.text == "Article"
        assert result.image_urls == (first, second)
        a, b = result.material.images
        assert a.asset_id != b.asset_id and writes == [b, a]
        assert cache.read(a) == cache.read(b) == raw
        assert result.cached and not result.assets and not h.asset_store.registry_path.exists()
        if isinstance(worker, IsolatedPackage):
            assert timer_cancelled.is_set()
        assert not h.clock.pending_sleep_count
        return result.content, result.image_urls, result.first_frames

    await compare(tmp_path, monkeypatch, read, max_images=4)


async def test_cache_io_error_fails_the_read_and_releases_sibling(tmp_path, monkeypatch):
    raw = image_bytes()

    async def read(h, request):
        started, stopped = asyncio.Event(), asyncio.Event()

        async def fetch(method, url, **options):
            if url == BASE:
                return page(b'<main>Page<img src="a"><img src="b"></main>', "text/html")
            if url == BASE + "b":
                started.set()
                try:
                    await stopped.wait()
                finally:
                    stopped.set()
            await started.wait()
            return page(raw)

        def fail(path, data):
            raise OSError("fictional-write-failure")

        request.side_effect = fetch
        try:
            with monkeypatch.context() as patch:
                patch.setattr("clytie.assets.web_cache.atomic_write", fail)
                failed = await read_with_gates(h, started, stopped)
                assert failed.status == "error" and failed.material is None
                assert "fictional-write-failure" not in failed.content
                await wait_for(stopped.is_set)
        finally:
            stopped.set()
        again = await call(h, url=BASE + "a")
        (ref,) = again.material.images
        assert request.await_count == 4 and h.asset_store.web_cache.read(ref) == raw
        return failed.status, again.content

    await compare(tmp_path, monkeypatch, read, max_images=2)


def start_read(h, kernel, inv):
    reg = next(r for r in h.registrations(CID, "tool") if r.key == "read_url")
    read_page = ToolCall(tool=reg.key, call_id="page", arguments={"url": BASE})
    return asyncio.create_task(
        kernel.execute(
            inv.trace_id,
            reg.plugin_id,
            read_page,
            Capability(h, CID, reg),
            inv,
            light=True,
            timeout_s=reg.declaration["timeout_s"],
        )
    )


@pytest.mark.parametrize(
    ("received_at", "response"),
    [
        (19.875, "article"),
        (20, "article"),
        (21, "direct"),
        (20, "disabled"),
        (19.875, "login"),
        (20 + 1 / 64, "login"),
        (19.875, "blocked_address"),
        (20, "blocked_address"),
        (19.875, "dns_failed"),
        (21, "dns_failed"),
    ],
)
async def test_page_deadline_includes_final_transfer_after_redirect(
    tmp_path, monkeypatch, received_at, response
):
    limit = 0 if response in ("disabled", "blocked_address") else 1
    select_web(monkeypatch, max_images=limit)
    calls, raw = [], image_bytes()
    async with owned_kernel(tmp_path) as (kernel, _):
        clock = kernel.clock
        _, inv, _ = await new_record(kernel)

        async def fetch(method, url, **options):
            calls.append((url, options["timeout_s"]))
            if url == BASE:
                clock.advance(3)
                return redirect("article")
            if url == BASE + "article":
                clock.advance(16)
                if response == "blocked_address":
                    raise ValueError(response)
                if response == "dns_failed":
                    raise OSError(response)
                if response == "direct":
                    return page(raw, "image/png")
                if response == "login":
                    return page(b"Login").model_copy(update={"status": 401})
                return page(b'<main>News<img src="photo"></main>', "text/html")
            return page(raw)

        h = web_host(tmp_path, SimpleNamespace(request=fetch), clock=clock, max_images=limit)
        worker = (await enable(h, "web-tools")).plugin
        send, cache = worker.process.write, h.asset_store.web_cache
        put = AsyncMock(wraps=cache.put)

        async def transfer(message):
            # 末跳后端已在第 19 秒返回，延迟的是交给工具的响应。
            if clock.monotonic() == 19:
                clock.advance(received_at - 19)
            await send(message)

        monkeypatch.setattr(worker.process, "write", transfer)
        monkeypatch.setattr(cache, "put", put)
        try:
            assert worker.pid != os.getpid()
            job = start_read(h, kernel, inv)
            await wait_for(job.done)
            result = job.result()
            assert clock.monotonic() == received_at
            assert calls[:2] == [(BASE, 20), (BASE + "article", 17)]
            if received_at < 20 and response == "article":
                assert result.status == "ok" and result.material.text == "News"
                assert calls[2:] == [(BASE + "photo", 10)]
                (ref,) = result.material.images
                assert cache.read(ref) == raw
            else:
                assert result.status == "error"
                expected = "needs_login" if response == "login" else response
                if received_at >= 20:
                    expected = "timeout"
                (row,) = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
                assert result.error.code == row["result"]["error"]["code"] == expected
                assert result.material is None and len(calls) == 2
                put.assert_not_awaited()
        finally:
            await h.close()
            await check_exit(worker)


@pytest.mark.parametrize(("page_at", "refill_at", "deadline"), [(1, 6.5, 16.5), (19, 25, 30)])
async def test_four_slots_include_writes_and_group_expiry_is_local(
    tmp_path, monkeypatch, page_at, refill_at, deadline
):
    async def read(h, request):
        worker = h.runtimes[CID, "web-tools"].plugin
        isolated = isinstance(worker, IsolatedPackage)
        cache, clock = h.asset_store.web_cache, h.clock
        put = cache.put
        images = [image_bytes(size=(n + 1, 2)) for n in range(6)]
        slots, writes = {}, []
        ready, first, late = asyncio.Event(), asyncio.Event(), asyncio.Event()
        on_deadline = asyncio.Event()
        delay_wake = isolated and deadline == 30
        if isolated:
            send, receive = worker.process.write, worker.process.worker_line
            writing, replied = set(), asyncio.Event()

            async def transfer(message):
                _, kind, value = json.loads(message)
                if b"text/html" in message:
                    clock.advance(0.5)
                if delay_wake and kind == "wake":
                    # 故意让恰好到期才完成的写入先回包。图组不得采纳这份引用。
                    on_deadline.set()
                    await replied.wait()
                await send(message)
                if kind == "response" and on_deadline.is_set() and value[0] in writing:
                    replied.set()

            async def dispatch():
                message = await receive()
                if message:
                    _, kind, value = json.loads(message)
                    if kind == "put":
                        writing.add(value[0])
                    if kind == "http" and first.is_set() and not late.is_set():
                        clock.advance(0.25)
                return message

            monkeypatch.setattr(worker.process, "write", transfer)
            monkeypatch.setattr(worker.process, "worker_line", dispatch)

        async def fetch(method, url, **options):
            if url == BASE + "next":
                return page(b"Next")
            assert tool_deadline.get() == 35
            if url == BASE:
                assert options["timeout_s"] == 20
                clock.advance(page_at if isolated else page_at + 0.5)
                tags = "".join(f'<img src="{i}">' for i in range(6))
                return page(f"<main>Photos{tags}</main>".encode(), "text/html")
            i = int(url.removeprefix(BASE))
            slots[i] = (clock.monotonic(), options["timeout_s"])
            await (ready if i < 4 else late).wait()
            return page(images[i])

        async def blocked(raw, mime, origin):
            writes.append(raw)
            gate = first if raw == images[0] else late
            if delay_wake and raw == images[1]:
                gate = on_deadline
            await gate.wait()
            return await put(raw, mime, origin)

        monkeypatch.setattr(cache, "put", blocked)
        request.side_effect = fetch
        kernel, _, _ = setup(h.home, clock=clock)
        _, inv, _ = await new_record(kernel)
        job = start_read(h, kernel, inv)
        try:
            await wait_for(lambda: len(slots) >= 4 or job.done())
            assert slots == dict.fromkeys(range(4), (page_at + 0.5, 10))
            ready.set()
            await wait_for(lambda: len(writes) >= 4 or job.done())
            assert set(writes) == set(images[:4]) and len(slots) == 4
            clock.advance(refill_at - clock.monotonic())
            first.set()
            await wait_for(lambda: len(slots) >= 5 or job.done())
            dispatched = refill_at + (0.25 if isolated else 0)
            assert slots[4] == (dispatched, deadline - dispatched)
            await clock.advance_and_drain(deadline - dispatched - 0.25)
            assert not job.done() and len(slots) == 5
            await clock.advance_and_drain(0.25)
            await wait_for(job.done)
            result = job.result()
            assert clock.monotonic() == deadline and len(slots) == 5
            if delay_wake:
                assert replied.is_set()
            assert result.status == "ok" and result.material.text == "Photos"
            assert not kernel.tokens[inv.trace_id].cancelled
            assert result.image_urls == (BASE + "0",) and "有 5 张图没能加载" in result.content
            (ref,) = result.material.images
            assert cache.read(ref) == images[0]
        finally:
            ready.set()
            first.set()
            late.set()
            on_deadline.set()
            if isolated:
                replied.set()
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            await kernel.bus.drain()
            kernel.ledger.close()
        assert (await call(h, url=BASE + "next")).material.text == "Next"
        assert request.await_count == 7
        return result.content, result.image_urls

    await compare(tmp_path, monkeypatch, read, max_images=6)


async def test_image_slot_notification_wait_counts_against_http(tmp_path, monkeypatch):
    select_web(monkeypatch, max_images=1)
    budgets = []

    async def fetch(method, url, **options):
        if url == BASE:
            return page(b'<main>Photos<img src="a"></main>', "text/html")
        budgets.append((h.clock.monotonic(), options["timeout_s"]))
        return page(image_bytes())

    h = web_host(tmp_path, SimpleNamespace(request=fetch), max_images=1)
    worker = (await enable(h, "web-tools")).plugin
    receive = worker.process.worker_line

    async def delay():
        line = await receive()
        if line and json.loads(line)[1] == "slot":
            h.clock.advance(3)
        return line

    monkeypatch.setattr(worker.process, "worker_line", delay)
    try:
        result = await call(h, url=BASE)
        assert result.image_urls == (BASE + "a",)
        assert budgets == [(3, 7)]
    finally:
        await h.close()
        await check_exit(worker)


@pytest.mark.parametrize("transfer", [0.5, 2])
async def test_image_http_ends_at_unpack_and_refill_starts_at_slot(tmp_path, monkeypatch, transfer):
    select_web(monkeypatch, max_images=5)
    first, second, last = asyncio.Event(), asyncio.Event(), asyncio.Event()
    held = asyncio.Event()
    budgets, writes = {}, []
    early, refill = image_bytes(), image_bytes(size=(2, 2))

    async with owned_kernel(tmp_path) as (kernel, _):
        clock = kernel.clock
        _, inv, _ = await new_record(kernel)

        async def fetch(method, url, **options):
            if url == BASE:
                tags = "".join(f'<img src="{i}">' for i in range(5))
                return page(f"<main>Photos{tags}</main>".encode(), "text/html")
            key = int(url.removeprefix(BASE))
            budgets[key] = clock.monotonic(), options["timeout_s"]
            if key == 0:
                await first.wait()
                return page(b"", "application/x-missing").model_copy(update={"status": 404})
            if key == 1:
                await second.wait()
                return page(early, "application/x-delay")
            await last.wait()
            return page(refill if key == 4 else b"")

        h = web_host(tmp_path, SimpleNamespace(request=fetch), clock=clock, max_images=5)
        worker = (await enable(h, "web-tools")).plugin
        prepare, put = worker.exchange.prepare, h.asset_store.web_cache.put

        async def delay(*args):
            message = await prepare(*args)
            if b"application/x-missing" in message:
                clock.advance(3)
            if b"application/x-delay" in message:
                clock.advance(transfer)
            return message

        async def record(raw, *args):
            if raw == early:
                held.set()
                await last.wait()
            writes.append(raw)
            return await put(raw, *args)

        monkeypatch.setattr(worker.exchange, "prepare", delay)
        monkeypatch.setattr(h.asset_store.web_cache, "put", record)
        job = start_read(h, kernel, inv)
        try:
            await wait_for(lambda: len(budgets) == 4)
            await clock.advance_and_drain(1)
            first.set()
            await wait_for(lambda: len(budgets) == 5)
            assert budgets[4] == (4, 10)
            await clock.advance_and_drain(5)
            second.set()
            if transfer < 1:
                await wait_for(held.is_set)
            await wait_for(lambda: clock.monotonic() == 9 + transfer)
            await clock.advance_and_drain(12 - clock.monotonic())
            last.set()
            await wait_for(job.done)
            result = job.result()
            expected = [early, refill] if transfer < 1 else [refill]
            assert result.status == "ok" and result.material.text == "Photos"
            assert result.image_urls == (
                (BASE + "1", BASE + "4") if transfer < 1 else (BASE + "4",)
            )
            assert [h.asset_store.web_cache.read(r) for r in result.material.images] == expected
            assert sorted(writes) == sorted(expected)
        finally:
            first.set()
            second.set()
            last.set()
            await asyncio.gather(job, return_exceptions=True)
            await h.close()
            await check_exit(worker)


async def test_direct_image_reuses_large_get_and_checks_limit_before_eviction(
    tmp_path, monkeypatch
):
    # 超过控制帧的有效图片，页上限与单图上限分别生效。
    raw = image_bytes() + bytes(range(256)) * 256

    async def read(h, request):
        cache = h.asset_store.web_cache
        h.material_image_fetcher(CID).max_bytes = len(raw)
        cache.configure({"max_bytes": len(raw) + 1})
        request.side_effect = [redirect("photo"), page(raw), page(raw + b"x"), page(raw)]
        direct = await call(h, url=BASE)
        assert direct.status == "ok" and direct.material.text == "公开图片直链。"
        assert direct.image_urls == (direct.material.url,) == (BASE + "photo",)
        (ref,) = direct.material.images
        assert ref.size == len(raw) and cache.read(ref) == raw
        over = await call(h, url=BASE + "over")
        assert over.status == "ok" and "超过单图上限" in over.content and not over.material.images
        assert cache.read(ref) == raw
        with cache.reply():
            assert cache.reserve([ref])
            full = await call(h, url=BASE + "full")
            assert (
                full.status == "ok" and "缓存空间不足" in full.content and not full.material.images
            )
        assert not cache.pins and cache.read(ref) == raw
        assert [r.args[1] for r in request.await_args_list] == [
            BASE + path for path in ("", "photo", "over", "full")
        ]
        assert all(r.kwargs["max_bytes"] == PAGE_LIMIT for r in request.await_args_list)
        assert not h.asset_store.registry_path.exists()
        return direct.content, over, full

    await compare(tmp_path, monkeypatch, read, max_images=1)


async def test_mixed_page_preserves_checked_order_and_failure_categories(tmp_path, monkeypatch):
    gif = image_bytes("GIF", animated=True)
    png = image_bytes()
    images = {"bad": png[:9], "animated": gif, "still": png}
    article = page(
        b'<main>Article<img src="bad"><img src="animated"><img src="unavailable">'
        b'<img src="still"><img src="extra"></main>',
        "text/html",
    )

    async def read(h, request):
        cache = h.asset_store.web_cache

        async def fetch(method, url, **options):
            if url == BASE:
                return article
            if url == BASE + "unavailable":
                raise OSError("connection_reset")
            return page(images[url.removeprefix(BASE)])

        request.side_effect = fetch
        result = await call(h, url=BASE)
        assert result.status == "ok" and result.material.text == "Article"
        assert result.first_frames == (True, False) and result.rejected_images == 1
        assert result.source_image_bytes == sum(map(len, images.values()))
        assert result.image_urls == (BASE + "animated", BASE + "still")
        first, second = result.material.images
        assert cache.read(second) == png and first.media_type == "image/png"
        with Image.open(BytesIO(cache.read(first))) as frame:
            assert frame.n_frames == 1 and frame.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
        assert "找到 5 张图，取得 3 张待核验，超出上限没取 1 张" in result.content
        assert "有 1 张图没能加载（下载失败）" in result.content
        assert "随资料附上 2 张（读取或解码失败）" in result.content
        assert request.await_count == 5
        assert all(
            req.args[1] != BASE + "extra"
            and "Authorization" not in req.kwargs["headers"]
            and req.kwargs["max_bytes"] == h.material_image_fetcher(CID).max_bytes
            for req in request.await_args_list[1:]
        )
        assert not h.asset_store.registry_path.exists()
        return result.content, result.image_urls

    await compare(tmp_path, monkeypatch, read, max_images=4)


@asynccontextmanager
async def verification_page(tmp_path, monkeypatch, first, second):
    select_web(monkeypatch, max_images=2)

    async def fetch(method, url, **options):
        if url == BASE:
            return page(b'<main>Article<img src="a"><img src="b"></main>', "text/html")
        return page(first if url == BASE + "a" else second)

    async with owned_kernel(tmp_path) as (kernel, _):
        _, inv, event = await new_record(kernel)
        h = web_host(tmp_path, SimpleNamespace(request=fetch), clock=kernel.clock, max_images=2)
        try:
            worker = (await enable(h, "web-tools")).plugin
            assert worker.pid != os.getpid()
            yield h, worker, kernel, inv, event.message.ref
        finally:
            await h.close()
        await check_exit(worker)
        await worker.join()
        assert not worker.io_tasks and not worker.unsettled
        await wait_for(lambda: kernel.ledger._owner.status()["finalizers"] == 0)


@pytest.mark.parametrize("exit_at", [None, "decode", "write"])
async def test_frame_at_verification_deadline_holds_lease_but_keeps_first_image(
    tmp_path, monkeypatch, exit_at
):
    from clytie.plugin_host import material_images

    png, gif = image_bytes(), image_bytes("GIF", animated=True)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    async with verification_page(tmp_path, monkeypatch, png, gif) as context:
        h, worker, kernel, inv, _ = context
        ledger, clock = kernel.ledger, kernel.clock
        cache = h.asset_store.web_cache
        write = cache._put

        def pause_frame(raw, mime, origin, source):
            if source is None:
                return write(raw, mime, origin, source)
            started.set()
            assert release.wait(PROCESS_WAIT_TIMEOUT)
            ref = write(raw, mime, origin, source)
            finished.set()
            return ref

        if exit_at == "decode":
            decoding, resume = threading.Event(), threading.Event()
            inspect = material_images.inspect_image

            def pause_decode(store, cid, ref, limit, cache):
                if ref.media_type == "image/gif":
                    decoding.set()
                    assert resume.wait(PROCESS_WAIT_TIMEOUT)
                return inspect(store, cid, ref, limit, cache)

            monkeypatch.setattr(material_images, "inspect_image", pause_decode)
        monkeypatch.setattr(cache, "_put", pause_frame)
        job = start_read(h, kernel, inv)
        try:
            if exit_at:
                phase = decoding if exit_at == "decode" else started
                await wait_for(phase.is_set)
                assert not worker.busy
                exited = asyncio.Event()
                reap = worker.process.reap_worker

                async def watched_reap(**kwargs):
                    await reap(**kwargs)
                    exited.set()

                monkeypatch.setattr(worker.process, "reap_worker", watched_reap)
                worker.process._process.kill()
                await check_exit(worker)
                await wait_for(exited.is_set)
                await clock.drain()
                if exit_at == "decode":
                    resume.set()
            await wait_for(lambda: started.is_set() or job.done())
            assert started.is_set()
            await clock.advance_and_drain(33.75)
            assert not job.done()
            await clock.advance_and_drain(0.25)
            await wait_for(job.done)
            result = job.result()
            assert result.status == "ok" and result.material.text == "Article"
            assert result.image_urls == (BASE + "a",) and result.first_frames == (False,)
            assert result.rejected_images == 1 and "随资料附上 1 张" in result.content
            (ref,) = result.material.images
            assert cache.read(ref) == png
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            assert row["status"] == "ok" and [i["cache"] for i in row["web_images"]] == [
                ref.asset_id
            ]
            assert not finished.is_set() and ledger._owner.status()["finalizers"] == 1
            if exit_at:
                assert worker.io_tasks and "web-tools" in h.pending_workers(CID)
                assert (await h.apply(h.plan_enable(CID, "web-tools").plan_id))["failed"] == [
                    "web-tools"
                ]
                joining = asyncio.Event()
                join = worker.join

                async def watched_join():
                    joining.set()
                    await join()

                monkeypatch.setattr(worker, "join", watched_join)
                closing = asyncio.create_task(h.close())
                await wait_for(joining.is_set)
                await clock.advance_and_drain(5)
                await wait_for(closing.done)
                status = closing.result()[CID]
                assert "web-tools" in status["not_stopped"] and not status["stopped"]
                assert worker.unsettled and ledger._owner.status()["finalizers"] == 1
        finally:
            if exit_at == "decode":
                resume.set()
            release.set()
            await asyncio.gather(job, return_exceptions=True)
    assert finished.is_set()


@pytest.mark.parametrize(
    ("stage", "finish"),
    [("frame", 33.75), ("frame", 34), ("frame", 34.25), ("still", 34.25), ("cancel", 34)],
)
async def test_verification_rechecks_deadline_when_timer_resumes_late(
    tmp_path, monkeypatch, stage, finish
):
    first = image_bytes()
    second = image_bytes(size=(3, 2)) if stage == "still" else image_bytes("GIF", animated=True)
    async with verification_page(tmp_path, monkeypatch, first, second) as context:
        h, _, kernel, inv, message = context
        clock, cache = kernel.clock, h.asset_store.web_cache
        sleep, read, write = clock.sleep, cache.read, cache._put
        started, release = threading.Event(), threading.Event()
        expired, resume = asyncio.Event(), asyncio.Event()
        frames = []

        async def late_timer(seconds):
            await sleep(seconds)
            if seconds == 34:
                expired.set()
                await resume.wait()

        def hold():
            started.set()
            assert release.wait(PROCESS_WAIT_TIMEOUT)

        def read_still(ref):
            raw = read(ref)
            if raw == second:
                hold()
            return raw

        def write_frame(raw, mime, origin, source):
            if source is None:
                return write(raw, mime, origin, source)
            hold()
            ref = write(raw, mime, origin, source)
            frames.append((source, ref))
            return ref

        monkeypatch.setattr(clock, "sleep", late_timer)
        if stage == "still":
            monkeypatch.setattr(cache, "read", read_still)
        else:
            monkeypatch.setattr(cache, "_put", write_frame)
        job = start_read(h, kernel, inv)
        cancel = None
        try:
            await wait_for(started.is_set)
            await clock.advance_and_drain(finish)
            assert expired.is_set() == (finish >= 34) and not job.done()
            if stage == "cancel":
                cancel = asyncio.create_task(
                    kernel.cancel(CID, inv.actor, "test_group", reply_to=message)
                )
                token = kernel.tokens[inv.trace_id]
                await wait_for(lambda: token.cancelled or cancel.done())
                assert token.reason == "cancelled"
            release.set()
            await wait_for(job.done)
            result = job.result()
            (row,) = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
            if stage != "still":
                ((source, frame),) = frames
                assert source.asset_id[:16] == frame.asset_id[:16]
            if cancel:
                assert await cancel == row["status"] == result.status == "cancelled"
                assert result.material is None and not row.get("web_images")
                return
            expected = (False, True) if finish < 34 else (False,)
            refs = result.material.images
            assert result.status == row["status"] == "ok" and result.material.text == "Article"
            assert result.first_frames == tuple(row["material_first_frames"]) == expected
            assert result.image_urls == (BASE + "a", BASE + "b")[: len(expected)]
            assert len(refs) == len(expected) and result.rejected_images == 2 - len(expected)
            assert [r.asset_id for r in refs] == [i["cache"] for i in row["web_images"]]
            assert read(refs[0]) == first and f"随资料附上 {len(expected)} 张" in result.content
            if len(refs) == 2:
                assert refs[1] == frame
        finally:
            release.set()
            resume.set()
            await asyncio.gather(job, return_exceptions=True)
            if cancel:
                await asyncio.gather(cancel, return_exceptions=True)
