"""用可控管道验证传输边界，真实执行者验证取消、失联与 Windows 句柄交接。"""

import asyncio
import json
import multiprocessing
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clytie.agent.service import Capability
from clytie.backup.coordination import run_sync
from clytie.plugin_host import credentials, exchange, tool_worker
from clytie.plugin_host.context import Http
from clytie.plugin_host.exchange import CAPACITY, LIMIT, Exchange
from clytie.plugin_host.isolated import IsolatedPackage, ToolFailure
from clytie.plugin_host.support import HostLog
from clytie.plugin_host.tool_worker import Clock, Request
from clytie.sdk import CredentialUnavailable
from clytie.sdk.testing import MockClock
from clytie.sdk.types import ToolCall

from .host_helpers import enable
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_isolated_tools import check_exit, wait_for
from .test_isolated_web import BASE, CID, call, citations, page, select_web, web_host
from .test_kernel_service import new_record
from .test_storage_kernel import owned_kernel

IDENTITY = ["run", "request", "execute", "call"]


async def test_oversize_input_keeps_first_stage_worker_available():
    runtime = SimpleNamespace(status="active", manifest=SimpleNamespace(id="echo-tool"))
    worker = IsolatedPackage(runtime, MockClock(), HostLog())
    worker.process = SimpleNamespace(write=AsyncMock(), reap_worker=AsyncMock())
    with pytest.raises(ToolFailure):
        await worker.request("prepare", "call", {"text": "x" * LIMIT})
    worker.process.write.assert_not_awaited()
    assert runtime.status == "active" and not worker.busy and not worker.withdrawn.cancelled


def test_frame_includes_utf8_envelope_and_newline(tmp_path):
    files = Exchange(tmp_path)
    overhead = len(files.pack(IDENTITY, "ok", ""))
    value = "字" + "x" * (LIMIT - overhead - 3)
    message = files.pack(IDENTITY, "ok", value)
    assert len(message) == LIMIT and message.endswith(b"\n")
    assert not list(tmp_path.iterdir())
    message = files.pack(IDENTITY, "ok", value + "x")
    assert len(message) < LIMIT and files.peak_files == 1
    assert files.unpack(*json.loads(message)) == value + "x"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("kind", ["http", "response"])
def test_oversize_control_does_not_spill_headers(tmp_path, kind):
    files = Exchange(tmp_path)
    with pytest.raises(ValueError, match="oversized frame"):
        files.pack(IDENTITY, kind, b"x" * LIMIT, 1, {"X-Test": "header" * LIMIT})
    assert not list(tmp_path.iterdir())


def test_references_belong_to_one_call_and_consumer(tmp_path):
    files = Exchange(tmp_path)
    key = [IDENTITY, "response", 1]
    ref = files.write(key, b"sample")
    for other in (
        [["run", "other", "execute", "call"], "response", 1],
        [IDENTITY, "http", 1],
        [IDENTITY, "response", 2],
    ):
        with pytest.raises(ValueError):
            files.read(other, ref)
    with pytest.raises(ValueError):
        files.read(key, ["../outside", *ref[1:]])
    assert files.read(key, ref) == b"sample"
    with pytest.raises(FileNotFoundError):
        files.read(key, ref)


@pytest.mark.parametrize("damage", ["length", "content", "link"])
async def test_corrupt_exchange_never_yields_partial_data(tmp_path, damage):
    files = Exchange()
    key = [IDENTITY, "ok", 0]
    ref = files.write(key, b"sample")
    path = files.root / ref[0]
    try:
        if damage == "link":
            os.link(path, tmp_path / "other")
        else:
            path.write_bytes(b"x" if damage == "length" else b"change")
        with pytest.raises(ValueError):
            files.read(key, ref)
    finally:
        await files.close()
    assert not files.root.exists()


async def test_space_counts_both_directions_until_consumption(monkeypatch):
    assert CAPACITY == 64 * 1024 * 1024
    monkeypatch.setattr(exchange, "CAPACITY", 10)
    host = Exchange()
    worker = Exchange(host.root)
    try:
        a = host.write("input", b"1234")
        b = worker.write("output", b"abcdef")
        assert (worker.peak_files, worker.peak_bytes) == (2, 10)
        assert worker.read("input", a) == b"1234"
        c = host.write("next", b"5678")
        with pytest.raises(FileExistsError):
            worker.write("output", b"uvwxyz")
        with pytest.raises(ValueError, match="exchange full"):
            worker.write("overflow", b"x")
        assert (host.root / b[0]).read_bytes() == b"abcdef"
        assert {p.name for p in host.root.iterdir()} == {b[0], c[0]}
        assert worker.read("next", c) == b"5678"
    finally:
        await host.close()


def _exchange_peer(root, pipe):
    peer = Exchange(root)
    for index in (1, 2):
        assert pipe.poll(PROCESS_WAIT_TIMEOUT)
        message = pipe.recv()
        reply = peer.pack(IDENTITY, "put", b"p" * (CAPACITY // 2), index)
        pipe.send((os.getpid(), CAPACITY, peer.peak_bytes, reply))
        assert pipe.poll(PROCESS_WAIT_TIMEOUT) and pipe.recv() == index
        data = peer.unpack(*json.loads(message), binary=True)
        pipe.send(len(data) == CAPACITY // 2 and data.count(b"h") == len(data))


async def test_full_duplex_capacity_reusable_after_consumption(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    host = Exchange()
    process = context.Process(target=_exchange_peer, args=(host.root, child))
    process.start()
    child.close()
    try:
        for index in (1, 2):
            parent.send(host.pack(IDENTITY, "response", b"h" * (CAPACITY // 2), index))
            assert parent.poll(PROCESS_WAIT_TIMEOUT)
            pid, limit, peak, reply = parent.recv()
            assert pid == process.pid != os.getpid()
            assert limit == peak == CAPACITY == 64 * 1024 * 1024
            assert sum(p.stat().st_size for p in host.root.iterdir()) == CAPACITY
            with pytest.raises(ValueError, match="exchange full"):
                host.write("extra", b"x")
            assert len(list(host.root.iterdir())) == 2
            data = host.unpack(*json.loads(reply), binary=True)
            assert len(data) == CAPACITY // 2 and data.count(b"p") == len(data)
            assert host.peak_bytes == CAPACITY and host.peak_files == 2
            parent.send(index)
            assert parent.poll(PROCESS_WAIT_TIMEOUT) and parent.recv()
            assert not list(host.root.iterdir())
        process.join(PROCESS_WAIT_TIMEOUT)
        assert process.exitcode == 0
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
            process.join(PROCESS_WAIT_TIMEOUT)
        await host.close()
    assert not host.root.exists()


def test_material_cannot_carry_assets_or_images(tmp_path):
    package = IsolatedPackage(None, MockClock(), HostLog())
    package.exchange = Exchange(tmp_path)
    asset = dict(asset_id="a" * 64, media_type="image/png", size=4, origin="fixture")
    data = dict(call_id="call", status="ok", content="sample", data={})
    with pytest.raises(ValueError, match="invalid tool response"):
        package._decode("execute", "call", "ok", dict(data, assets=[asset]))
    with pytest.raises(ValueError, match="invalid tool response"):
        material = dict(title="sample", text="sample", url=BASE, images=[asset])
        package._decode("execute", "call", "ok", dict(data, material=material))


def callback_pair(tmp_path):
    files = Exchange(tmp_path)
    clock = Clock()
    service = SimpleNamespace(read=AsyncMock(), request=AsyncMock())
    ctx = SimpleNamespace(http=service, credentials=service)
    package = IsolatedPackage(SimpleNamespace(ctx=ctx), MockClock(), HostLog())
    package.exchange = files
    package.identity = IDENTITY
    package.pending = asyncio.get_running_loop().create_future()
    sent = []
    package.process = SimpleNamespace(write=AsyncMock(side_effect=sent.append))
    state = SimpleNamespace(exchange=files, clock=clock)
    worker = Request(IDENTITY, SimpleNamespace(write=sent.append, flush=lambda: None), state)

    clock.update(package._stamp())
    return worker, package, service, sent


async def worker_http(worker, method="GET", **options):
    tool_worker._current.set(worker)
    return await tool_worker.Http().request(method, BASE, **options)


async def test_http_budget_includes_send_lock_and_unpack(tmp_path, monkeypatch):
    worker, package, backend, sent = callback_pair(tmp_path)
    backend.request.return_value = page(b"ok")
    package.runtime.ctx.http = Http(backend, package.clock)
    unpack = package.exchange.unpack

    def delayed_unpack(identity, kind, *args):
        data = unpack(identity, kind, *args)
        if kind == "http":
            package.clock.advance(1)
        return data

    monkeypatch.setattr(package.exchange, "unpack", delayed_unpack)

    async def invoke(method="GET", **options):
        async with worker.sending:
            job = asyncio.create_task(worker_http(worker, method, **options))
            await wait_for(lambda: worker.active or job.done())
            # 等发送锁期间，另一回调使执行端可见时钟前进。
            package.clock.advance(2)
            worker.state.clock.update(package._stamp())
        while not job.done():
            await wait_for(lambda: sent or job.done())
            if sent:
                package.outstanding = 1
                await package._serve(*json.loads(sent.pop()))
                identity, _, reply = json.loads(sent.pop())
                worker.reply(identity, reply)
        return await job

    await invoke(timeout_s=5)
    assert backend.request.await_args.kwargs["timeout_s"] == 2
    with pytest.raises(TimeoutError):
        await invoke(timeout_s=3)
    with pytest.raises(ValueError, match="^fetch_failed$"):
        await invoke(timeout_s=0)
    backend.request.assert_awaited_once()

    # POST 回传期间每次投递到线程池都要排队。新页应从最后一次等待结束后计时。
    run = package.exchange.run
    queued_responses = []

    async def queued(func, *args):
        if func == package.exchange.unpack and args[1] == "response":
            queued_responses.append(args[2][2])
        package.clock.advance(0.25)
        return await run(func, *args)

    monkeypatch.setattr(package.exchange, "run", queued)
    await invoke("POST")
    assert backend.request.await_args.kwargs["timeout_s"] == 30
    assert worker.state.clock.monotonic() == package.clock.monotonic()
    assert (await invoke()).body == b"ok"
    assert not queued_responses

    backend.request.return_value = page(b"x" * LIMIT)
    assert (await invoke()).body == b"x" * LIMIT
    assert queued_responses == ["file"] and not list(tmp_path.iterdir())


async def test_empty_clock_skips_file_queue_but_file_clock_still_expires(tmp_path, monkeypatch):
    _, package, _, sent = callback_pair(tmp_path)
    files = package.exchange
    run = files.run

    async def queued(func, *args):
        package.clock.advance(0.25)
        return await run(func, *args)

    monkeypatch.setattr(files, "run", queued)
    package.page_deadline = 20
    package.clock.advance(19.875)
    package.outstanding = 2
    await package._serve(IDENTITY, "clock", [1, None, "inline", None])
    ref = files.write([IDENTITY, "clock", 2], b"null")
    await package._serve(IDENTITY, "clock", [2, None, "file", ref])

    first, second = (json.loads(line)[2] for line in sent)
    assert first[0] == 1 and first[1][0][1] == 19.875 and first[1][1] is None
    assert second[0] == 2 and second[1][1] == "timeout"
    assert not package.outstanding and not list(tmp_path.iterdir())


async def test_closed_service_errors_and_callback_ownership(tmp_path):
    worker, package, service, sent = callback_pair(tmp_path)
    clock = worker.state.clock

    async def invoke(kind):
        job = asyncio.create_task(
            worker.ask(kind, "ref") if kind == "credential" else worker_http(worker)
        )
        await wait_for(lambda: sent or job.done())
        identity, method, request = json.loads(sent.pop())
        package.outstanding = 1
        await package._serve(identity, method, request)
        response = sent.pop()
        assert b"private-detail" not in response
        _, _, payload = json.loads(response)
        with pytest.raises(RuntimeError):
            worker.reply(["old", *identity[1:]], payload)
        with pytest.raises(RuntimeError):
            worker.reply(identity, [payload[0] + 1, *payload[1:]])
        worker.reply(identity, payload)
        with pytest.raises(RuntimeError):
            worker.reply(identity, payload)
        return await job

    for code in ("unknown_ref", "not_permitted", "missing", "empty", "unreadable"):
        service.read.side_effect = CredentialUnavailable(code)
        with pytest.raises(CredentialUnavailable) as caught:
            await invoke("credential")
        assert caught.value.code == code
    service.request.side_effect = OSError("private-detail")
    with pytest.raises(OSError, match="^fetch_failed$"):
        await invoke("http")
    service.request.side_effect = ValueError("private-detail max_bytes")
    with pytest.raises(ValueError, match="^max_bytes$"):
        await invoke("http")
    clock.update(["2000-01-01T00:00:04+00:00", 4])
    clock.update(["2000-01-01T00:00:01+00:00", 1])
    assert clock.monotonic() == clock.now().second == 4


async def test_oversize_credential_is_unavailable_without_post_or_spill(tmp_path, monkeypatch):
    select_web(monkeypatch)
    backend = SimpleNamespace(request=AsyncMock(return_value=page(b"text")))
    host = web_host(tmp_path, backend)
    (tmp_path / "secrets/key.txt").write_text("marker" * LIMIT, encoding="utf-8")
    try:
        worker = (await enable(host, "web-tools")).plugin
        result = await call(host, "search_web", query="sample")
        assert result.error.code == "credential_unavailable"
        assert not worker.exchange.peak_files and not backend.request.called
        assert (await call(host, url=BASE)).material.text == "text"
    finally:
        await host.close()


async def execute(kernel, host, inv, tool):
    reg = next(r for r in host.registrations(CID, "tool") if r.key == tool)
    args = {"url": BASE} if tool == "read_url" else {"query": "sample"}
    request = ToolCall(call_id="sample", tool=tool, arguments=args)
    return await kernel.execute(
        inv.trace_id,
        reg.plugin_id,
        request,
        Capability(host, CID, reg),
        inv,
        light=tool == "read_url",
    )


@pytest.mark.parametrize("fault", ["read_cancel", "write_exit", "credential_exit"])
async def test_file_handle_outlives_waiter_but_not_finalization(tmp_path, monkeypatch, fault):
    select_web(monkeypatch)
    async with owned_kernel(tmp_path) as (kernel, _):
        kernel.reactions.enabled = False
        ledger = kernel.ledger
        _, inv, _ = await new_record(kernel)
        body = b"x" * (33_000 if fault == "read_cancel" else LIMIT + 1)
        backend = SimpleNamespace(request=AsyncMock(return_value=page(body)))
        host = web_host(tmp_path, backend, clock=kernel.clock)
        opened, release = threading.Event(), threading.Event()
        job = None
        try:
            worker = (await enable(host, "web-tools")).plugin
            files = worker.exchange
            # 在真实文件句柄仍打开时暂停宿主工作线程。
            tool = "read_url"
            if fault == "credential_exit":
                tool = "search_web"
                local_os = SimpleNamespace(**vars(os))
                stream = None

                def pause(*args, **kwargs):
                    nonlocal stream
                    stream = os.fdopen(*args, **kwargs)
                    opened.set()
                    assert release.wait(PROCESS_WAIT_TIMEOUT)
                    return stream

                local_os.fdopen = pause
                monkeypatch.setattr(credentials, "os", local_os)
            else:
                usage = files._usage

                def while_open():
                    usage()
                    opened.set()
                    assert release.wait(PROCESS_WAIT_TIMEOUT)

                monkeypatch.setattr(files, "_usage", while_open)
            job = asyncio.create_task(execute(kernel, host, inv, tool))
            await wait_for(lambda: opened.is_set() or job.done())
            assert opened.is_set()
            if fault == "read_cancel":
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await job
                expected = "cancelled"
            else:
                worker.process._process.kill()
                await wait_for(job.done)
                assert (await job).error.code == "tool_failed"
                expected = "error"
            await check_exit(worker)
            if fault == "credential_exit":
                assert not stream.closed and worker.callbacks
            else:
                assert files.jobs and len(list(files.root.iterdir())) == 1
                backend.request.assert_awaited_once()
            assert worker.unsettled
            assert ledger._owner.status()["finalizers"] == 1
            await wait_for(lambda: not kernel.tasks)
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            assert row["status"] == expected and row["result"]["material"] is None
        finally:
            release.set()
            if job:
                await asyncio.gather(job, return_exceptions=True)
            await host.close()
        assert not worker.unsettled and not files.root.exists()
        assert not worker.callbacks and not files.jobs
        if fault == "credential_exit":
            assert stream.closed
            backend.request.assert_not_awaited()
        await wait_for(lambda: ledger._owner.status()["finalizers"] == 0)


@pytest.mark.parametrize("failure", ["page_timeout", "service_cancel"])
async def test_search_settles_while_http_cleanup_is_pending(tmp_path, monkeypatch, failure):
    select_web(monkeypatch)
    slow, other, cleaning, release = (asyncio.Event() for _ in range(4))

    async def request(method, url, **options):
        if method == "POST":
            return citations(2)
        if url == BASE:
            return page(b"next call")
        if url == BASE + "0":
            other.set()
            if failure == "service_cancel":
                await slow.wait()
                raise asyncio.CancelledError
            return page(b'<time datetime="2000-01-01"></time>', "text/html")
        slow.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
        return page(b"late")

    async with owned_kernel(tmp_path) as (kernel, _):
        kernel.reactions.enabled = False
        _, inv, _ = await new_record(kernel)
        host = web_host(tmp_path, SimpleNamespace(request=request), clock=kernel.clock)
        ledger = kernel.ledger
        close = job = None
        try:
            worker = (await enable(host, "web-tools")).plugin
            job = asyncio.create_task(execute(kernel, host, inv, "find_web_images"))
            await wait_for(lambda: slow.is_set() and other.is_set())
            if failure == "page_timeout":
                await kernel.clock.advance_and_drain(5)
            await wait_for(job.done)
            if failure == "service_cancel":
                with pytest.raises(asyncio.CancelledError):
                    await job
                assert not kernel.tokens[inv.trace_id].cancelled
            else:
                result = await job
                assert result.status == "ok"
                assert [s.published_at for s in result.material.sources] == ["2000-01-01", None]
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            if failure == "service_cancel":
                assert row["status"] == row["error"]["code"] == "cancelled"
            else:
                assert row["status"] == "ok"
            assert cleaning.is_set() and ledger._owner.status()["finalizers"] == 1
            assert (await call(host, url=BASE)).material.text == "next call"
            close = asyncio.create_task(host.close())
            await check_exit(worker)
            assert worker.unsettled and not close.done()
            assert ledger._owner.status()["finalizers"] == 1
        finally:
            release.set()
            if job:
                await asyncio.gather(job, return_exceptions=True)
            await (close or host.close())
        await wait_for(lambda: not ledger._owner.status()["finalizers"])
        assert not worker.unsettled and not worker.callbacks and not worker.exchange.root.exists()


async def test_unresponsive_search_uses_grace_before_reaping(tmp_path, monkeypatch):
    select_web(monkeypatch)
    entered, stopped, notified = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wait(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async with owned_kernel(tmp_path) as (kernel, channel):
        ledger, clock = kernel.ledger, kernel.clock
        _, inv, _ = await new_record(kernel)
        backend = SimpleNamespace(request=AsyncMock(side_effect=wait))
        host = web_host(tmp_path, backend, clock=clock)
        try:
            worker = (await enable(host, "web-tools")).plugin
            send = worker.process.write

            async def write(data):
                await send(data)
                if json.loads(data)[1] == "cancel":
                    notified.set()

            monkeypatch.setattr(worker.process, "write", write)
            job = asyncio.create_task(execute(kernel, host, inv, "find_web_images"))
            await wait_for(lambda: entered.is_set() or job.done())
            assert entered.is_set()
            cancel = asyncio.create_task(kernel.cancel(CID, inv.actor, "test_group"))
            await wait_for(notified.is_set)
            await clock.advance_and_drain(kernel.grace - 1)
            assert worker.busy and worker.process.returncode is None and not stopped.is_set()
            await clock.advance_and_drain(1)
            await wait_for(lambda: cancel.done() and job.done() and stopped.is_set())
            assert await cancel == "cancelled"
            assert (await job).status == "cancelled"
            await check_exit(worker)
            await kernel.reactions.drain()
            (row,) = await run_sync(ledger, ledger.rows, "invocation")
            assert row["status"] == row["error"]["code"] == "cancelled"
            assert not channel.text and not kernel.task_slots.running
            backend.request.assert_awaited_once()
        finally:
            await host.close()
        assert not worker.callbacks and not worker.exchange.root.exists()
        await wait_for(lambda: ledger._owner.status()["finalizers"] == 0)


async def test_busy_cannot_mask_cancel_committed_after_initial_read(tmp_path, monkeypatch):
    from .test_isolated_calls import delay_cancel_notice
    from .test_kernel_service import Capability as LocalTool

    select_web(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return page(b"ok")

    async with owned_kernel(tmp_path) as (kernel, _):
        kernel.reactions.enabled = False
        _, inv, _ = await new_record(kernel)
        first = ToolCall(call_id="first", tool="local", arguments={})
        await kernel.execute(inv.trace_id, "local-tool", first, LocalTool(kernel.clock), inv)
        host = web_host(tmp_path, SimpleNamespace(request=slow), clock=kernel.clock)
        committed, notify = delay_cancel_notice(kernel, monkeypatch)
        busy = cancel = None
        try:
            await enable(host, "web-tools")
            busy = asyncio.create_task(call(host, url=BASE))
            await wait_for(entered.is_set)
            key = Capability.idempotency_key

            async def before_key(self, *args):
                nonlocal cancel
                cancel = asyncio.create_task(kernel.cancel(CID, inv.actor, "test_group"))
                await wait_for(committed.is_set)
                assert not kernel.tokens[inv.trace_id].cancelled
                return await key(self, *args)

            monkeypatch.setattr(Capability, "idempotency_key", before_key)
            result = await execute(kernel, host, inv, "read_url")
            assert result.status == result.error.code == "cancelled"
            assert not busy.done()
            (previous,) = await run_sync(kernel.ledger, kernel.ledger.rows, "invocation")
            assert previous["tool"] == "local"
        finally:
            notify.set()
            release.set()
            await asyncio.gather(*(job for job in (busy, cancel) if job))
            await host.close()
