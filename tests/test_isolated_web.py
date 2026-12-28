"""原版网页工具通过同一宿主入口、假后端及注入时钟对照两种执行路径。"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from clytie.plugin_host import PluginHost
from clytie.plugin_host.http import HttpBackend, media_download_limit
from clytie.plugin_host.isolated import IsolatedPackage
from clytie.sdk import CancelToken
from clytie.sdk.testing import MockClock
from clytie.sdk.testing.samples import sample_invocation
from clytie.sdk.types import HttpResponse, ToolCall

from .host_helpers import enable, host
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_isolated_tools import check_exit, wait_for
from .test_plugin_credentials import CREDENTIAL_FILE
from .test_vision_image import encoded_image

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")

CID = "companion_a"
BASE = "https://fictional.example/"
PAGE_LIMIT = 3 * 1024 * 1024


def select_web(monkeypatch, *, max_images=None):
    def disabled(config):
        return config.get("read_url", {}).get("max_images") == 0

    policy = disabled
    if max_images is not None:
        from clytie.plugin_host.isolated import ImageTool

        policy = ImageTool("read_url", lambda c: c.get("read_url", {}).get("max_images", 4))

    monkeypatch.setattr(
        PluginHost,
        "_offline_tools",
        {"web-tools": policy},
    )


def web_config(model="fictional", *, max_images=None):
    return {
        "enabled": True,
        "config": {
            "model": model,
            "credential": "search_key",
            "read_url": {"max_images": max_images or 0},
        },
    }


def web_host(tmp_path, backend, *, clock=None, model="fictional", max_images=None):
    h = host(tmp_path, clock=clock, backends=lambda cid, pid: {"http": backend} if backend else {})
    h.configure(CID, plugins={"web-tools": web_config(model, max_images=max_images)})
    h.credentials = {"search_key": {CREDENTIAL_FILE: "key.txt", "plugins": ["web-tools"]}}
    (tmp_path / "secrets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "secrets/key.txt").write_text("fictional-marker-first", encoding="utf-8")
    return h


async def call(h, tool="read_url", **arguments):
    request = ToolCall(tool=tool, call_id="call", arguments=arguments)
    return await h.execute_tool(CID, tool, request, sample_invocation(), CancelToken())


def page(body, mime="text/plain"):
    return HttpResponse(status=200, headers={"Content-Type": mime}, body=body)


def citations(count=1, *, published_at=None, summary="Fictional report"):
    text, annotations = "", []
    for i in range(count):
        text += summary
        annotations.append(
            dict(
                type="url_citation",
                title=f"Result {i}",
                url=BASE + str(i),
                start_index=len(text),
                end_index=len(text) + 1,
                published_at=published_at,
            )
        )
        text += "*"
    part = dict(type="output_text", text=text, annotations=annotations)
    output = [dict(type="message", content=[part])]
    return page(json.dumps({"output": output}).encode(), "application/json")


async def compare(
    tmp_path,
    monkeypatch,
    scenario,
    *,
    start=None,
    zone=timezone.utc,
    grant=True,
    model="fictional",
    max_images=None,
):
    outcomes = []
    for isolated in (False, True):
        if isolated:
            select_web(monkeypatch, max_images=max_images)
        backend = SimpleNamespace(request=AsyncMock())
        clock = MockClock(start, local_tz=zone)
        h = web_host(
            tmp_path / ("worker" if isolated else "local"),
            backend,
            clock=clock,
            model=model,
            max_images=max_images,
        )
        if not grant:
            h.credentials.clear()
        try:
            with patch.object(PluginHost, "_entry", wraps=PluginHost._entry) as load:
                runtime = await enable(h, "web-tools")
                assert isinstance(runtime.plugin, IsolatedPackage) is isolated
                if isolated:
                    worker = runtime.plugin
                    pid = worker.pid
                    assert pid != os.getpid()
                    tools = h.registrations(CID, "tool")
                    assert {r.key for r in tools} == {"search_web", "read_url", "find_web_images"}
                    assert all(r.implementation.package is worker for r in tools)
                outcomes.append(await scenario(h, backend.request))
                assert load.call_count == int(not isolated)
                if isolated:
                    assert worker.pid == pid and worker.process.returncode is None
                    assert not list(worker.exchange.root.iterdir())
        finally:
            closed = await h.close()
        assert not closed[CID]["not_stopped"]
        if isolated:
            await check_exit(worker)
            assert not worker.callbacks and not worker.exchange.jobs
            assert not worker.exchange.root.exists()
    assert outcomes[0] == outcomes[1]


async def test_read_small_page_returns_complete_oversize_result(tmp_path, monkeypatch):
    async def read(h, request):
        body = b"a" * 33_000
        request.return_value = page(body)
        result = await call(h, url=BASE)
        assert result.status == "ok" and result.material.text == body.decode()
        assert result.content.endswith("\n" + result.material.text)
        assert len(result.model_dump_json().encode()) > 64 * 1024
        request.assert_awaited_once()
        return result, request.call_args

    await compare(tmp_path, monkeypatch, read)


@pytest.mark.parametrize(
    "mode", ["omitted", "empty", "enabled", "missing_backend", "unselected_policy"]
)
async def test_offline_gate_fails_before_real_network_or_registration(tmp_path, monkeypatch, mode):
    select_web(monkeypatch)
    if mode == "unselected_policy":
        # 第一阶段的选包方式不能开放新服务。
        monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({"web-tools"}))
    backend = None if mode == "missing_backend" else SimpleNamespace(request=AsyncMock())
    h = web_host(tmp_path, backend)
    setting = web_config()
    if mode == "omitted":
        del setting["config"]["read_url"]
    elif mode in ("empty", "enabled"):
        setting["config"]["read_url"] = {} if mode == "empty" else {"max_images": 1}
    h.configure(CID, plugins={"web-tools": setting})
    try:
        plan = h.plan_enable(CID, "web-tools")
        assert plan.ok
        with patch.object(HttpBackend, "__init__", side_effect=AssertionError) as create:
            with patch.object(PluginHost, "_entry", side_effect=AssertionError) as load:
                assert (await h.apply(plan.plan_id))["failed"] == ["web-tools"]
            create.assert_not_called()
            load.assert_not_called()
        assert not h.registrations(CID, "tool")
        assert not h.is_active(CID, "web-tools")
        assert h.settings[CID]["plugins"]["web-tools"] == setting
    finally:
        await h.close()


async def test_search_without_credential_grant_does_not_request(tmp_path, monkeypatch):
    async def search(h, request):
        assert not hasattr(h.runtimes[CID, "web-tools"].ctx, "credentials")
        result = await call(h, "search_web", query="fictional")
        assert result.error.code == "credential_unavailable"
        request.assert_not_awaited()
        return result

    await compare(tmp_path, monkeypatch, search, grant=False)


async def test_page_limits_follow_call_context_and_preserve_bytes(tmp_path, monkeypatch):
    async def read(h, request):
        url = BASE + "a" * 70_000
        text = '测试"\\' * (PAGE_LIMIT // 6)
        body = text.encode("gbk")
        assert len(body) == PAGE_LIMIT
        request.return_value = page(body, "text/plain; charset=gbk")
        full = await call(h, url=url)
        assert request.call_args.args == ("GET", url)
        assert full.status == "ok" and full.material.url == url
        assert full.material.text == text and full.content.endswith(text)
        request.return_value = page(body + b"x")
        over = await call(h, url=BASE)
        assert over.error.code == "too_large" and over.material is None
        request.return_value = page(b"just over")
        token = media_download_limit.set(8)
        try:
            limited = await call(h, url=BASE)
        finally:
            media_download_limit.reset(token)
        assert limited.error.code == "too_large"
        allowed = await call(h, url=BASE)
        assert allowed.material.text == "just over"
        assert [r.kwargs["max_bytes"] for r in request.await_args_list] == [
            PAGE_LIMIT,
            PAGE_LIMIT,
            8,
            PAGE_LIMIT,
        ]
        return full, over, limited, allowed

    await compare(tmp_path, monkeypatch, read)


def redirect(location, body=b""):
    return HttpResponse(status=302, headers={"Location": location}, body=body)


async def test_redirect_budget_and_failures_keep_image_free_read_available(tmp_path, monkeypatch):
    async def read(h, request):
        async def fetch(method, url, **options):
            if url == BASE + "go":
                h.clock.advance(3)
                return redirect("article")
            if url == BASE + "article":
                return page(b'<article>News<img src="photo"></article>', "text/html")
            if url == BASE + "downgrade":
                return redirect("http://fictional.example/")
            if url == BASE + "private":
                return redirect("https://blocked.example/")
            if url == "https://blocked.example/":
                raise ValueError("blocked_address")
            if url == BASE + "late":
                raise TimeoutError()
            if url == BASE + "reset":
                raise OSError("connection_reset")
            assert url == BASE + "direct"
            return page(encoded_image("PNG"))

        request.side_effect = fetch
        article = await call(h, url=BASE + "go")
        assert article.material.text == "News" and article.material.url == BASE + "article"
        assert "找到 1 张图" in article.content and not article.material.images
        assert [r.kwargs["timeout_s"] for r in request.await_args_list] == [20, 17]
        errors = [
            await call(h, url=BASE + path) for path in ("downgrade", "private", "late", "reset")
        ]
        assert [r.error.code for r in errors] == [
            "redirect_failed",
            "blocked_address",
            "timeout",
            "connection_reset",
        ]
        direct = await call(h, url=BASE + "direct")
        assert (
            direct.material.text == "未开启取图。"
            and not direct.assets
            and not direct.material.images
        )
        assert not h.asset_store.web_cache.root.exists()
        assert request.await_count == 8
        assert all(r.kwargs["follow_redirects"] is False for r in request.await_args_list)
        return article, errors, direct, request.await_args_list

    await compare(tmp_path, monkeypatch, read)


async def test_concurrent_probes_preserve_order_across_dst_and_midnight(tmp_path, monkeypatch):
    # 搜索开始时当地为夏令时的 6 月 30 日深夜。1 月 1 日的日界采用冬令时。
    start = datetime(2026, 7, 1, 3, 59, 59, tzinfo=timezone.utc)

    async def search(h, request):
        started, arrivals, finished = [], [], []
        full, following = asyncio.Event(), asyncio.Event()
        worker = h.runtimes[CID, "web-tools"].plugin
        if isinstance(worker, IsolatedPackage):
            # 对端已经读到首次跳转，宿主写管道的等待者可能尚未返回。
            write = worker.process.write

            async def delayed(message):
                # 搜索回复的传输发生在各候选页面开始计时之前。
                if b"application/json" in message and json.loads(message)[1] == "response":
                    h.clock.advance(5.25)
                await write(message)
                if full.is_set():
                    await following.wait()

            monkeypatch.setattr(worker.process, "write", delayed)

        gates = [asyncio.Event() for _ in range(10)]

        async def fetch(method, url, **options):
            if method == "POST":
                h.clock.advance(2)
                if not isinstance(worker, IsolatedPackage):
                    h.clock.advance(5.25)
                return citations(10)
            index, *hops = url.removeprefix(BASE).split("/")
            i = int(index)
            if not hops:
                started.append(i)
                if len(started) == 10:
                    full.set()
                await full.wait()
                if i:
                    await following.wait()
            else:
                following.set()
            if len(hops) < 3:
                return redirect(url + "/hop", b"x" * 59_000)
            arrivals.append(i)
            await gates[i].wait()
            finished.append(i)
            if i == 2:
                raise OSError("dns_failed")
            date = {
                0: "2026-01-01T04:30:00Z",
                1: "2026-01-01T05:00:00Z",
                3: "2026-07-01T03:59:59Z",
                4: "2026-07-01T04:00:00Z",
            }.get(i, f"2026-05-{i:02}")
            return page(f'<time datetime="{date}"></time>'.encode(), "text/html")

        request.side_effect = fetch
        job = asyncio.create_task(
            call(h, "search_web", query="demo", recent_days=181, max_results=3)
        )
        try:
            await wait_for(lambda: len(arrivals) == 10 or job.done())
            assert sorted(arrivals) == list(range(10))
            for i in reversed(arrivals):
                gates[i].set()
                await wait_for(lambda: i in finished or job.done())
            assert finished == arrivals[::-1]
            await wait_for(job.done)
        finally:
            full.set()
            following.set()
            for gate in gates:
                gate.set()
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        result = job.result()
        assert h.clock.monotonic() == 7.25
        assert request.await_count == 41
        post, *probes = request.await_args_list
        assert "from 2026-01-01 through 2026-06-30" in json.loads(post.kwargs["body"])["input"]
        assert all(
            r.args[0] == "GET"
            and r.kwargs["headers"] == {"User-Agent": "Clytie"}
            and r.kwargs["max_bytes"] == 512 * 1024
            and r.kwargs["timeout_s"] == 5
            and not r.kwargs["follow_redirects"]
            for r in probes
        )
        assert result.status == "ok"
        assert [s.url for s in result.material.sources] == [BASE + str(i) for i in (1, 3, 5)]
        return result, post, sorted(r.args[1] for r in probes)

    await compare(tmp_path, monkeypatch, search, start=start, zone=ZoneInfo("America/New_York"))


async def test_search_reads_current_grant_and_keeps_reading_after_failure(tmp_path, monkeypatch):
    from clytie.plugin_host.exchange import Exchange

    # 长配置和 POST 正文都超帧，只有头部留在控制通道。两端消费前检查实际文件。
    first_value = "fictional-marker-first" + "a" * (33 * 1024)
    snapshots = []
    write, read = Exchange.write, Exchange.read

    def capture_write(self, key, data):
        ref = write(self, key, data)
        snapshots.extend(path.read_bytes() for path in self.root.iterdir())
        return ref

    def capture_read(self, key, ref):
        snapshots.extend(path.read_bytes() for path in self.root.iterdir())
        return read(self, key, ref)

    monkeypatch.setattr(Exchange, "write", capture_write)
    monkeypatch.setattr(Exchange, "read", capture_read)

    async def search(h, request):
        def marker(value):
            (h.home / "secrets/key.txt").write_text(value, encoding="utf-8")

        async def fetch(method, url, **options):
            if method == "POST":
                data = citations(3, summary="Fictional report " * 1600)
                return HttpResponse(
                    status=200, headers={"X-Test": "fictional-response-header"}, body=data.body
                )
            if url == BASE + "0":
                return page(b'<time datetime="2026-01-04"></time><p>Report</p>', "text/html")
            raise OSError("fictional-transport-detail")

        request.side_effect = fetch
        marker(first_value)
        first = await call(h, "search_web", query="fictional-query", max_results=2)
        assert first.status == "ok"
        assert [s.published_at for s in first.material.sources] == ["2026-01-04", None]
        assert sorted(r.args[1] for r in request.await_args_list[1:]) == [BASE + "0", BASE + "1"]
        marker("fictional-marker-second")
        second = await call(h, "find_web_images", query="fictional-query", recent_days=1)
        assert second.error.code == "no_results"
        assert second.content == "没有找到能确认在这段时间内发布的结果"
        marker(" ")
        failed = await call(h, "search_web", query="fictional-query")
        assert failed.error.code == "credential_unavailable"
        assert request.await_count == 7
        read = await call(h, url=BASE + "0")
        assert read.status == "ok"
        calls = request.await_args_list
        posts = [r for r in calls if r.args[0] == "POST"]
        assert [r.kwargs["headers"]["Authorization"] for r in posts] == [
            "Bearer " + first_value,
            "Bearer fictional-marker-second",
        ]
        assert "from 2026-01-05 through 2026-01-05" in json.loads(posts[1].kwargs["body"])["input"]
        assert all(
            r.kwargs["max_bytes"] == 20 * 1024 * 1024 and r.kwargs["timeout_s"] == 30 for r in posts
        )
        assert all(not r.kwargs["follow_redirects"] for r in calls)
        assert all(r.kwargs["headers"] == {"User-Agent": "Clytie"} for r in calls if r not in posts)
        diagnostics = repr((h.log.entries, h.failures))
        for value in (
            "fictional-marker",
            "fictional-transport-detail",
            "fictional-response-header",
        ):
            assert value not in diagnostics + repr((first, second, failed, read))
        assert "fictional-query" not in diagnostics and "Fictional report" not in diagnostics
        return first, second, failed, read, posts

    await compare(
        tmp_path,
        monkeypatch,
        search,
        start=datetime(2026, 1, 4, 16, tzinfo=timezone.utc),
        zone=timezone(timedelta(hours=8)),
        model="m" * (65 * 1024),
    )
    assert any(b"tool_choice" in data for data in snapshots)
    assert any(b"annotations" in data for data in snapshots)
    assert any(b"material" in data for data in snapshots)
    for marker in (b"fictional-marker", b"Authorization", b"fictional-response-header"):
        assert not any(marker in data for data in snapshots)
