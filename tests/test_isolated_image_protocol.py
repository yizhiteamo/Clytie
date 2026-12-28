"""离线图片工具授权、回调归属与单次下载消费。"""

import asyncio
import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clytie.plugin_host import tool_worker
from clytie.plugin_host.context import AssetWriter
from clytie.plugin_host.exchange import LIMIT
from clytie.plugin_host.invocations import Frame, ToolAssetWrites, bind
from clytie.plugin_host.isolated import ImageCall, ImageTool, IsolatedPackage
from clytie.plugin_host.support import HostLog
from clytie.sdk import CancelToken
from clytie.sdk.testing import MockClock
from clytie.sdk.types import AssetRef

from .host_helpers import enable
from .process_timeouts import PROCESS_WAIT_TIMEOUT
from .test_isolated_exchange import IDENTITY, callback_pair, worker_http
from .test_isolated_tools import check_exit, wait_for
from .test_isolated_web import (
    BASE,
    CID,
    call,
    citations,
    page,
    redirect,
    select_web,
    web_config,
    web_host,
)
from .test_material_image_host import image_bytes

PID = "web-tools"


@pytest.mark.parametrize(
    "setting, maximum", [(None, 4), ({}, 4), ({"max_images": 0}, 0), ({"max_images": 20}, 20)]
)
async def test_image_limit_and_search_isolation(tmp_path, monkeypatch, setting, maximum):
    select_web(monkeypatch, max_images=maximum)
    raw = image_bytes()
    urls = []
    hops = [BASE + f"hop{i}" for i in range(3)] if maximum == 20 else []

    async def fetch(method, url, **options):
        if method == "POST":
            return citations(published_at="2000-01-01")
        urls.append(url)
        if url in hops:
            return redirect((hops + [BASE])[hops.index(url) + 1])
        if url == BASE:
            tags = "".join(f'<img src="{n}">' for n in range(21))
            return page(f"<main>Article{tags}</main>".encode(), "text/html")
        return page(raw)

    h = web_host(tmp_path, SimpleNamespace(request=fetch))
    config = web_config()
    if setting is None:
        del config["config"]["read_url"]
    else:
        config["config"]["read_url"] = setting
    h.configure(CID, plugins={PID: config})
    try:
        runtime = await enable(h, PID)
        worker = runtime.plugin
        assert isinstance(worker, IsolatedPackage)
        pid = worker.pid
        assert pid != os.getpid()
        if setting is None:
            for name in ("search_web", "find_web_images"):
                result = await call(h, name, query="test")
                assert result.material.sources and not result.material.images and not result.assets
            assert not urls and not h.asset_store.web_cache.root.exists()
        result = await call(h, url=hops[0] if hops else BASE)
        assert urls[: len(hops) + 1] == hops + [BASE]
        assert result.status == "ok" and len(result.material.images) == maximum
        if hops:
            # 每跳一次 GET 与解包后校时，另有组计时和逐图 GET、写入。
            assert worker.sequence == 4 * 2 + 1 + 2 * maximum and not worker.outstanding
        assert len(urls) == len(hops) + maximum + 1 and BASE + str(maximum) not in urls
        if maximum:
            assert result.image_urls == tuple(BASE + str(i) for i in range(maximum))
        else:
            direct = await call(h, url=BASE + "off")
            assert "未开启取图" in direct.content and not direct.material.images
            assert not h.asset_store.web_cache.root.exists()
        tools = h.registrations(CID, "tool")
        assert {r.key for r in tools} == {"read_url", "search_web", "find_web_images"}
        assert pid == worker.pid and all(r.implementation.package is worker for r in tools)
        assert not h.asset_store.registry_path.exists()
    finally:
        await h.close()
    await check_exit(worker)


async def test_image_grant_requires_live_registered_execute_and_exact_get():
    clock = MockClock()
    manifest = SimpleNamespace(id=PID, data={"requires": {"sdk": ">=0.31,<1"}})
    runtime = SimpleNamespace(
        manifest=manifest, companion_id=CID, granted_permissions={"assets.write", "network.public"}
    )
    host = SimpleNamespace(
        runtimes={(CID, PID): runtime},
        service_agents={},
        material_image_fetcher=lambda cid: SimpleNamespace(max_bytes=1024),
    )
    policy = ImageTool("reader", lambda _: 4)
    package = runtime.plugin = IsolatedPackage(runtime, clock, HostLog(), policy, host)
    formal = SimpleNamespace(put=AsyncMock())
    runtime.ctx = SimpleNamespace(asset_writer=AssetWriter(formal, CID, PID, host), config={})
    reg = SimpleNamespace(key="reader", plugin_id=PID, implementation=package.factory("reader"))
    runtime.registrations = (reg,)
    frame = Frame(
        CID,
        PID,
        SimpleNamespace(cancel=CancelToken(), actor=None, conversation=None),
        tool_registration=reg,
    )
    raw = image_bytes()
    ref = AssetRef(asset_id="e" * 64, media_type="image/png", size=len(raw), origin=PID)
    cache = SimpleNamespace(put=AsyncMock(return_value=ref))
    host.asset_store = SimpleNamespace(web_cache=cache)
    writes = ToolAssetWrites(CID, PID, {}, cache)
    with bind(frame, preparing=True):
        with pytest.raises(PermissionError):
            ImageCall(package)
    with bind(frame, writes=writes):
        for target, key, invalid in (
            (runtime, "granted_permissions", {"assets.write"}),
            (runtime, "granted_permissions", {"network.public"}),
            (runtime, "registrations", ()),
            (manifest, "data", {"requires": {"sdk": ">=0.30,<1"}}),
            (writes, "cache", None),
            (reg, "key", "search"),
            (host, "service_agents", {CID: SimpleNamespace(scope_allows=lambda *_: False)}),
            (runtime, "plugin", object()),
        ):
            original = getattr(target, key)
            setattr(target, key, invalid)
            with pytest.raises(PermissionError):
                ImageCall(package)
            setattr(target, key, original)
        images = ImageCall(package)
        images.slot(1)
        with pytest.raises(ValueError):
            images.slot(1)

        def download(branch, index):
            if branch not in images.slots:
                images.slot(branch)
            images.begin(branch, index, 0, 10)
            frame.downloads[asyncio.current_task()] = raw, BASE + str(branch)
            images.downloaded(branch, index)
            assert images.received(branch, index)
            with pytest.raises(ValueError):
                images.received(branch, index)

        download(1, 1)
        download(2, 2)
        download(1, 3)
        for branch, get, mime in [(1, 1, "image/png"), (1, 2, "image/png"), (1, 3, "image/jpeg")]:
            with pytest.raises(ValueError):
                await images.put(raw, [branch, get, mime, PID], 4)
        with pytest.raises(ValueError):
            await images.put(raw + b"x", [2, 2, "image/png", PID], 5)
        download(3, 6)
        images.revoke(6)
        with pytest.raises(ValueError):
            await images.put(raw, [3, 6, "image/png", PID], 7)
        cache.put.assert_not_awaited()
        control = [1, 3, "image/png", PID]
        with pytest.raises(ValueError):
            images.validate([ref])
        assert await images.put(memoryview(raw).tobytes(), control, 8) == (
            None,
            ref.model_dump(mode="json"),
        )
        with pytest.raises(ValueError):
            await images.put(raw, control, 9)
        assert frame.image_urls == {ref.asset_id: BASE + "1"}
        cache.put.assert_awaited_once()
        formal.put.assert_not_awaited()
        images.validate([ref])
        with pytest.raises(ValueError):
            images.validate([ref.model_copy(update={"size": 1})])
        with pytest.raises(ValueError):
            images.validate([ref, ref])
        images.revoke(8)
        with pytest.raises(ValueError):
            images.validate([ref])
    with pytest.raises(PermissionError):
        images.validate([ref])


async def test_cancel_while_packing_releases_only_unsent_file(tmp_path, monkeypatch):
    worker, package, _, sent = callback_pair(tmp_path)
    files = package.exchange
    old = files.write("old", b"sample")
    opened, release = threading.Event(), threading.Event()

    def pause():
        opened.set()
        assert release.wait(PROCESS_WAIT_TIMEOUT)

    monkeypatch.setattr(files, "_usage", pause)
    job = asyncio.create_task(worker_http(worker, "POST", body=b"x" * LIMIT))
    try:
        await wait_for(lambda: opened.is_set() or job.done())
        assert opened.is_set()
        job.cancel()
        assert files.jobs and len(list(tmp_path.iterdir())) == 2
    finally:
        release.set()
        await asyncio.gather(job, return_exceptions=True)
    await wait_for(lambda: not files.jobs)
    assert job.cancelled() and not sent
    assert list(tmp_path.iterdir()) == [tmp_path / old[0]]
    assert worker.sequence == 0 and not worker.callbacks


async def test_timer_uses_its_own_number_and_original_budget(tmp_path):
    worker, package, _, sent = callback_pair(tmp_path)
    tool_worker._current.set(worker)
    clock = worker.state.clock
    worker.sequence = 62
    started = asyncio.Event()

    async def sleep():
        started.set()
        await clock.sleep(5)

    async with worker.sending:
        timer = asyncio.create_task(sleep())
        await started.wait()
        package.clock.advance(2)
        clock.update(package._stamp())
    await wait_for(lambda: sent)
    identity, kind, (index, sample, seconds) = json.loads(sent.pop())
    assert kind == "sleep" and (index, sample, seconds) == (63, 0, 5)
    package.clock.advance(1)
    package.outstanding = 1
    waking = asyncio.create_task(package._wake(identity, index, sample + seconds))
    other = asyncio.create_task(worker_http(worker))
    await wait_for(lambda: sent and package.clock.pending_sleep_count)
    assert json.loads(sent.pop())[2][0] == 64
    await package.clock.advance_and_drain(2)
    await waking
    identity, kind, reply = json.loads(sent.pop())
    assert kind == "wake" and reply[0] == index
    with pytest.raises(RuntimeError):
        worker.reply(identity, [64, reply[1]], kind)
    worker.reply(identity, reply, kind)
    await timer
    assert clock.monotonic() == 5 and not other.done()
    with pytest.raises(RuntimeError):
        worker.reply(identity, reply, kind)
    with pytest.raises(RuntimeError):
        await worker_http(worker)
    assert not sent and worker.sequence == 64
    # 第 64 项刚被局部撤销，原回复已经携文件在途。必须消费一次，不向插件交付。
    other.cancel()
    await wait_for(lambda: sent)
    assert json.loads(sent.pop()) == [IDENTITY, "withdraw", 64]
    message = package.exchange.pack(
        IDENTITY, "response", b"x" * LIMIT, 64, [package._stamp(), None, [200, {}]]
    )
    assert list(tmp_path.iterdir())
    _, _, reply = json.loads(message)
    worker.reply(IDENTITY, reply)
    with pytest.raises(asyncio.CancelledError):
        await other
    with pytest.raises(RuntimeError):
        worker.reply(IDENTITY, reply)
    assert not worker.callbacks and not list(tmp_path.iterdir())
