"""用真实执行者验证独立取消、在途写入和交换容量故障。"""

import asyncio
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clytie.backup.coordination import run_sync
from clytie.plugin_host.exchange import CAPACITY, LIMIT

from .host_helpers import enable
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_isolated_exchange import execute
from .test_isolated_tools import check_exit, wait_for
from .test_isolated_web import BASE, CID, call, page, select_web, web_host
from .test_isolated_web_images import start_read
from .test_kernel_service import new_record
from .test_material_image_host import image_bytes
from .test_storage_kernel import owned_kernel

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


async def test_cache_thread_remains_owned_after_worker_exit(tmp_path, monkeypatch):
    select_web(monkeypatch, max_images=1)
    raw = image_bytes()
    backend = SimpleNamespace(request=AsyncMock(return_value=page(raw)))
    entered, release = threading.Event(), threading.Event()
    async with owned_kernel(tmp_path) as (kernel, channel):
        ledger = kernel.ledger
        kernel.reactions.enabled = False
        _, inv, _ = await new_record(kernel)
        h = web_host(tmp_path, backend, clock=kernel.clock, max_images=1)
        cache = h.asset_store.web_cache
        write = cache._put
        saved = []

        def hold(*args):
            entered.set()
            assert release.wait(PROCESS_WAIT_TIMEOUT)
            saved.append(write(*args))
            return saved[-1]

        monkeypatch.setattr(cache, "_put", hold)
        job = None
        try:
            worker = (await enable(h, "web-tools")).plugin
            job = asyncio.create_task(execute(kernel, h, inv, "read_url"))
            await wait_for(lambda: entered.is_set() or job.done())
            assert entered.is_set() and worker.io_tasks
            worker.process._process.kill()
            await wait_for(job.done)
            assert (await job).error.code == "tool_failed"
            await check_exit(worker)
            assert worker.unsettled and worker.io_tasks and worker.exchange.root.exists()
            assert ledger._owner.status()["finalizers"] == 1
            assert not h.registrations(CID, "tool") and not saved
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            assert row["status"] == "error" and row["result"]["material"] is None
        finally:
            release.set()
            if job:
                await asyncio.gather(job, return_exceptions=True)
            await h.close()
        await wait_for(lambda: not ledger._owner.status()["finalizers"])
        backend.request.assert_awaited_once()
        (ref,) = saved
        assert cache.read(ref) == raw and not cache.pins
        assert not worker.unsettled and not worker.io_tasks and not worker.exchange.root.exists()
        assert not await run_sync(ledger, ledger.rows, "intent")
        assert len(await run_sync(ledger, ledger.rows, "invocation")) == 1


async def test_image_service_cancellation_does_not_strand_group_timer(tmp_path, monkeypatch):
    select_web(monkeypatch, max_images=2)
    slow, release, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fetch(method, url, **kwargs):
        if url == BASE:
            return page(b'<main>Photos<img src="a"><img src="b"></main>', "text/html")
        if url == BASE + "a":
            await slow.wait()
            await wait_for(lambda: worker.wake in worker.serving)
            raise asyncio.CancelledError
        if url == BASE + "b":
            slow.set()
            try:
                await release.wait()
            finally:
                cleaned.set()
        return page(b"Next")

    h = web_host(tmp_path, SimpleNamespace(request=fetch), max_images=2)
    job = None
    try:
        worker = (await enable(h, "web-tools")).plugin
        job = asyncio.create_task(call(h, url=BASE))
        await wait_for(job.done)
        with pytest.raises(asyncio.CancelledError):
            await job
        assert cleaned.is_set() and not worker.outstanding and not worker.callbacks
        assert not h.clock.pending_sleep_count
        assert (await call(h, url=BASE + "next")).material.text == "Next"
    finally:
        release.set()
        if job:
            await asyncio.gather(job, return_exceptions=True)
        await h.close()
    await check_exit(worker)


def hold_transfers(monkeypatch, files, *, skip_first):
    held, release = [], threading.Event()
    usage = files._usage

    def pause():
        nonlocal skip_first
        usage()
        if skip_first:
            skip_first = False
            return
        held.append(True)
        assert release.wait(PROCESS_WAIT_TIMEOUT)

    monkeypatch.setattr(files, "_usage", pause)
    return held, release


async def test_page_timeout_keeps_file_until_late_pack_finishes(tmp_path, monkeypatch):
    select_web(monkeypatch, max_images=1)
    async with owned_kernel(tmp_path) as (kernel, _):
        clock, ledger = kernel.clock, kernel.ledger
        _, inv, _ = await new_record(kernel)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def fetch(method, url, **options):
            if url == BASE:
                clock.advance(19)
                return page(b"X" * 80_000)
            entered.set()
            await resume.wait()
            return page(b"Next")

        h = web_host(tmp_path, SimpleNamespace(request=fetch), clock=clock, max_images=1)
        worker = (await enable(h, "web-tools")).plugin
        files, pid = worker.exchange, worker.pid
        held, release = hold_transfers(monkeypatch, files, skip_first=False)
        job = start_read(h, kernel, inv)
        follow = None
        try:
            await wait_for(lambda: held or job.done())
            assert held and pid != os.getpid()
            await clock.advance_and_drain(1)
            await wait_for(job.done)
            assert job.result().status == "error" and job.result().error.code == "timeout"
            assert clock.monotonic() == 20 and not worker.inflight and not worker.outstanding
            await clock.advance_and_drain(16)
            assert len(files.jobs) == len(list(files.root.iterdir())) == 1
            assert ledger._owner.status()["finalizers"] == 1

            # 下一次执行已复用编号 1，旧响应只可弃置。
            follow = asyncio.create_task(call(h, url=BASE + "next"))
            await wait_for(entered.is_set)
            current = worker.inflight[1]
            release.set()
            await wait_for(lambda: not ledger._owner.status()["finalizers"])
            assert not files.jobs and not list(files.root.iterdir())
            assert worker.inflight[1] is current and not current.done()
            resume.set()
            await wait_for(follow.done)
            assert follow.result().material.text == "Next" and worker.pid == pid
        finally:
            release.set()
            resume.set()
            await asyncio.gather(job, *([follow] if follow else []), return_exceptions=True)
            await h.close()
        await check_exit(worker)
        assert not files.root.exists()


@pytest.mark.parametrize("get_read", [True, False], ids=["request_read", "response_write"])
async def test_image_timeout_refills_while_four_transfers_remain_open(
    tmp_path, monkeypatch, get_read
):
    select_web(monkeypatch, max_images=5)
    raw = image_bytes()
    large = raw.ljust(80_000, b"x")
    suffix = "x" * 80_000 if get_read else ""
    tags = "".join(f'<img src="{i}/{suffix}">' for i in range(4))
    article = page(f'<main>Article{tags}<img src="4"></main>'.encode(), "text/html")
    sent = []

    async def fetch(method, url, **options):
        if url == BASE:
            return article
        if url == BASE + "next":
            return page(b"Next")
        key = url.removeprefix(BASE).partition("/")[0]
        sent.append((key, clock.monotonic(), options["timeout_s"]))
        return page(raw if key == "4" else large)

    async with owned_kernel(tmp_path) as (kernel, _):
        ledger, clock = kernel.ledger, kernel.clock
        _, inv, _ = await new_record(kernel)
        h = web_host(tmp_path, SimpleNamespace(request=fetch), clock=clock, max_images=5)
        worker = (await enable(h, "web-tools")).plugin
        files, pid = worker.exchange, worker.pid
        # 长路径使主页面也要经交换文件传递，先放行页面本身。
        held, release = hold_transfers(monkeypatch, files, skip_first=get_read)
        job = start_read(h, kernel, inv)
        try:
            await wait_for(lambda: job.done() or len(held) == 4 and worker.wake in worker.serving)
            assert pid != os.getpid() and len(held) == 4 and not job.done()
            initial = [] if get_read else [(str(i), 0, 10) for i in range(4)]
            assert sorted(sent) == initial
            await clock.advance_and_drain(10)
            await wait_for(job.done)
            result = job.result()
            assert sorted(sent) == [*initial, ("4", 10, 5)]
            assert result.status == "ok" and result.material.text == "Article"
            assert result.image_urls == (BASE + "4",) and "有 4 张图没能加载" in result.content
            (ref,) = result.material.images
            assert h.asset_store.web_cache.read(ref) == raw
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            assert row["status"] == "ok" and [r["cache"] for r in row["web_images"]] == [
                ref.asset_id
            ]
            assert not worker.outstanding and not worker.inflight
            assert (await call(h, url=BASE + "next")).material.text == "Next"
            await clock.advance_and_drain(26)
            sizes = [path.stat().st_size for path in files.root.iterdir()]
            assert len(sizes) == len(files.jobs) == 4
            assert min(sizes) > LIMIT if get_read else max(sizes) == 0
            assert ledger._owner.status()["finalizers"] == 1
            release.set()
            await wait_for(lambda: not ledger._owner.status()["finalizers"])
            assert not files.jobs and not list(files.root.iterdir()) and not worker.callbacks
            assert sorted(sent) == [*initial, ("4", 10, 5)]
            assert (await call(h, url=BASE + "next")).material.text == "Next"
            assert worker.pid == pid and worker.process.returncode is None
        finally:
            release.set()
            await asyncio.gather(job, return_exceptions=True)
            await h.close()
        await check_exit(worker)
        assert not files.root.exists()


@pytest.mark.parametrize("put_read", [False, True], ids=["response_write", "put_read"])
async def test_group_withdraws_response_before_exchange_thread_finishes(
    tmp_path, monkeypatch, put_read
):
    select_web(monkeypatch, max_images=2)
    raw = image_bytes()
    large = raw.ljust(80_000, b"x")

    async def fetch(method, url, **kwargs):
        if url == BASE:
            return page(b'<main>Article<img src="a"><img src="b"></main>', "text/html")
        if url == BASE + "next":
            return page(b"Next")
        return page(raw if url == BASE + "a" else large)

    async with owned_kernel(tmp_path) as (kernel, _):
        ledger, clock = kernel.ledger, kernel.clock
        _, inv, _ = await new_record(kernel)
        h = web_host(tmp_path, SimpleNamespace(request=fetch), clock=clock, max_images=2)
        worker = (await enable(h, "web-tools")).plugin
        files = worker.exchange
        writes = AsyncMock(wraps=h.asset_store.web_cache.put)
        monkeypatch.setattr(h.asset_store.web_cache, "put", writes)
        # 宿主先打开 GET 回包写句柄，随后才打开反向 put 文件读句柄。
        held, release = hold_transfers(monkeypatch, files, skip_first=put_read)
        job = start_read(h, kernel, inv)
        try:
            await wait_for(lambda: held and any(d.ref for d in worker.images.downloads.values()))
            await clock.advance_and_drain(15)
            await wait_for(job.done)
            result = job.result()
            assert result.status == "ok" and result.material.text == "Article"
            assert result.image_urls == (BASE + "a",)
            assert not worker.outstanding and not worker.inflight and len(worker.packing) == 1
            assert (await call(h, url=BASE + "next")).material.text == "Next"
            await clock.advance_and_drain(21)
            assert files.jobs and files.peak_bytes == len(large)
            (pending,) = files.root.iterdir()
            assert pending.stat().st_size == (len(large) if put_read else 0)
            assert ledger._owner.status()["finalizers"] == 1
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            assert row["status"] == "ok" and len(row["web_images"]) == 1
            release.set()
            await wait_for(lambda: not ledger._owner.status()["finalizers"])
            assert not files.jobs and not worker.callbacks and not worker.packing
            assert not list(files.root.iterdir())
            writes.assert_awaited_once()
            assert writes.await_args.args[0] == raw
            assert (await call(h, url=BASE + "next")).material.text == "Next"
            assert worker.process.returncode is None
        finally:
            release.set()
            await asyncio.gather(job, return_exceptions=True)
            await h.close()
        await check_exit(worker)
        assert not files.root.exists()


async def test_overlapping_images_overflow_retires_until_explicit_enable(tmp_path, monkeypatch):
    select_web(monkeypatch, max_images=4)
    picture = image_bytes()
    large = picture.ljust(CAPACITY // 4, b"x")
    release = threading.Event()
    reserved = []
    failed = threading.Event()

    async def fetch(method, url, **kwargs):
        if url == BASE:
            return page(b'<img src="a"><img src="b"><img src="c"><img src="d">', "text/html")
        if url == BASE + "next":
            return page(picture)
        if url == BASE + "d":
            await wait_for(lambda: len(reserved) == 3)
            return page(large + b"x")
        return page(large)

    h = web_host(tmp_path, SimpleNamespace(request=fetch), max_images=4)
    job = None
    try:
        worker = (await enable(h, "web-tools")).plugin
        exchange = worker.exchange
        usage = exchange._usage

        def hold():
            try:
                usage()
            except ValueError:
                failed.set()
                raise
            reserved.append(True)
            assert release.wait(PROCESS_WAIT_TIMEOUT)

        monkeypatch.setattr(exchange, "_usage", hold)
        job = asyncio.create_task(call(h, url=BASE))
        await wait_for(job.done)
        result = job.result()
        assert result.error.code == "tool_failed" and not result.material and failed.is_set()
        await check_exit(worker)
        assert worker.unsettled and len(list(exchange.root.iterdir())) == 3
        assert not h.registrations(CID, "tool") and not h.asset_store.web_cache.root.exists()
        release.set()
        await worker.join()
        assert not exchange.root.exists() and not exchange.jobs and not worker.callbacks
        assert not (await h.apply(h.plan_disable(CID, "web-tools").plan_id))["failed"]
        replacement = (await enable(h, "web-tools")).plugin
        assert replacement.run != worker.run and replacement.exchange.root != exchange.root
        next_result = await call(h, url=BASE + "next")
        (ref,) = next_result.material.images
        assert h.asset_store.web_cache.read(ref) == picture
    finally:
        release.set()
        if job:
            await asyncio.gather(job, return_exceptions=True)
        await h.close()
    await check_exit(replacement)
    assert not replacement.exchange.root.exists()
