import asyncio
import hashlib
import io
import json
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from clytie.sdk import CancelToken
from clytie.sdk.testing import FakeContext, MockClock
from clytie.sdk.testing.lifecycle import with_clock_timeout
from clytie.sdk.testing.samples import sample_invocation
from clytie.sdk.types import HttpResponse, ToolCall

from .test_web import load_plugin


def picture(fmt="PNG", number=0):
    stream = io.BytesIO()
    Image.new("RGB", (12, 12), (number, 123, 45)).save(stream, format=fmt)
    return stream.getvalue()


@pytest.fixture
async def site(tmp_path):
    paths, requests, blocked = {}, [], []

    async def handle(request):
        response = paths[request.path]
        if callable(response):
            return await response(request)
        return response

    app = web.Application()
    app.router.add_get("/{path:.*}", handle)
    async with (
        TestServer(app, host="127.0.0.1") as server,
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session,
    ):

        async def read(
            *, maximum=None, image_limit=1024, clock=None, url="http://fictional.example/post"
        ):
            config = {"model": "fictional-search", "credential": "search_key"}
            if maximum is not None:
                config["read_url"] = {"max_images": maximum}
            ctx = FakeContext(
                "web-tools",
                config=config,
                root=tmp_path,
                clock=clock,
                permissions=("assets.write", "network.public"),
            )

            async def request_local(method, url, options):
                parsed = urlsplit(url)
                if parsed.hostname != "fictional.example":
                    blocked.append(url)
                    raise ValueError("blocked_address")
                requests.append((parsed.path, options))
                async with session.request(
                    method,
                    server.make_url(parsed.path),
                    headers=options["headers"],
                    allow_redirects=False,
                ) as res:
                    body = await res.read()
                    if len(body) > options.get("max_bytes", image_limit):
                        raise ValueError("HTTP response exceeds max_bytes")
                    return HttpResponse(status=res.status, headers=dict(res.headers), body=body)

            async def request(method, url, **options):
                return await with_clock_timeout(
                    request_local(method, url, options), ctx.clock, options["timeout_s"]
                )

            ctx.http.request = request
            plugin = load_plugin()
            await plugin.start(ctx)
            tool = plugin.create_read()
            inv = sample_invocation()
            call = ToolCall(tool="read_url", call_id="call", arguments={"url": url})
            return await tool.execute(await tool.prepare(call, inv), inv, CancelToken())

        yield paths, requests, blocked, read


def html(body, status=200):
    return web.Response(text=body, content_type="text/html", status=status)


async def test_asset_write_failure_cancels_other_downloads(tmp_path):
    ctx = FakeContext("web-tools", root=tmp_path, permissions=("assets.write", "network.public"))
    started, stopped = asyncio.Event(), asyncio.Event()

    async def request(method, url, **options):
        if url.endswith("/post"):
            return HttpResponse(
                status=200,
                headers={"Content-Type": "text/html"},
                body=b'<main>article<img src="/first"><img src="/second"></main>',
            )
        if url.endswith("/first"):
            await started.wait()
            return HttpResponse(status=200, headers={}, body=picture())
        try:
            started.set()
            await stopped.wait()
        finally:
            stopped.set()

    async def fail_write(*args):
        raise OSError("asset store unavailable")

    ctx.http.request = request
    ctx.asset_writer.put = fail_write
    plugin = load_plugin()
    await plugin.start(ctx)
    tool = plugin.create_read()
    inv = sample_invocation()
    call = ToolCall(
        tool="read_url", call_id="call", arguments={"url": "http://fictional.example/post"}
    )
    try:
        with pytest.raises(OSError, match="asset store unavailable"):
            await tool.execute(await tool.prepare(call, inv), inv, CancelToken())
        assert stopped.is_set()
    finally:
        stopped.set()


def test_manifest_declares_limits_and_read_first():
    manifest = json.loads((Path(__file__).resolve().parents[1] / "plugin.json").read_text("utf-8"))
    assert manifest["version"] == "0.5.0" and manifest["requires"]["sdk"] == ">=0.43,<1.0"
    assert "assets.write" in manifest["permissions"] and "network.public" in manifest["permissions"]
    assert all(tool["light"] for tool in manifest["contributes"]["tools"])
    read = next(t for t in manifest["contributes"]["tools"] if t["name"] == "read_url")
    assert read["timeout_s"] == 35
    assert all(word in read["description"] for word in ("图片", "先读", "没读过", "原因"))
    config = manifest["config"]["properties"]["read_url"]["properties"]["max_images"]
    assert config.pop("x-ui")["unit"] == "张"
    assert config == {"type": "integer", "minimum": 0, "maximum": 20, "default": 4}


@pytest.mark.parametrize("body", ["", "<main>Loading…</main>"])
async def test_preview_fallback_uses_title_description_and_twitter_image(site, body):
    paths, calls, _, read = site
    paths["/post"] = html(
        '<head><meta property="og:title" content="虚构预览">'
        '<meta name="twitter:description" content="示例简介">'
        '<meta name="twitter:image" content="/cover"></head>' + body
    )
    paths["/cover"] = web.Response(body=picture())
    result = await read()
    assert result.status == "ok" and result.material.title == "虚构预览"
    assert "示例简介" in result.material.text and "只读到了链接预览" in result.material.text
    assert [path for path, _ in calls] == ["/post", "/cover"]
    assert [ref.media_type for ref in result.material.images] == ["image/png"]
    assert not result.assets


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (404, "Not found", "http_404"),
        (403, "", "needs_login"),
        (200, '<main>请先登录<input type="password"></main>', "needs_login"),
        (200, "<p>请完成人机验证后继续访问</p>", "needs_verification"),
        (
            200,
            "<title>环境异常</title><p>当前环境异常，请完成验证后继续访问。</p>",
            "needs_verification",
        ),
        (200, "<p>Verify you are human to continue.</p>", "needs_verification"),
        (200, '<form><input name="captcha"></form>', "needs_verification"),
        (200, "<p>虚构文章简述了人机验证的历史。</p>", None),
    ],
)
async def test_previews_do_not_disguise_errors_or_challenges(site, status, body, reason):
    paths, calls, _, read = site
    paths["/post"] = html(
        '<meta property="og:video" content="https://example.invalid/movie">'
        '<meta property="og:title" content="Preview">'
        '<meta property="og:image" content="/cover">' + body,
        status,
    )
    paths["/cover"] = web.Response(body=picture())
    result = await read()
    if reason:
        assert result.status == "error" and result.error.code == reason and not result.material
        assert [p for p, _ in calls] == ["/post"]
    else:
        assert result.status == "ok" and "历史" in result.material.text


async def test_redirected_article_images_keep_order_and_filter_decorations(site):
    paths, calls, _, read = site
    paths["/post"] = web.Response(status=302, headers={"Location": "/published/story"})
    prose = "A fictional report on migrating birds and their feeding grounds. " * 4
    paths["/published/story"] = html(
        '<head><title>Article</title><meta property="og:description" content="migrating birds">'
        '<meta property="og:image" content="first"><meta name="twitter:image" content="other">'
        '</head><nav><img src="nav"></nav><img src="outside"><main>'
        + prose
        + '<img src="first#thumbnail"><img src="second"><img src="data:image/png,x">'
        '<img src="small" width="40"><img src="tiny" height="99">'
        '<img src="logo.SVG?v=4"><img src="third"><aside><img src="aside"></aside>'
        '<img src="fourth"></main>'
    )
    images = []
    for name, fmt in zip(("first", "second", "third", "fourth"), ("GIF", "JPEG", "WEBP", "PNG")):
        data = picture(fmt)
        images.append(hashlib.sha256(data).hexdigest())
        paths["/published/" + name] = web.Response(body=data, content_type="text/plain")
    result = await read()
    assert result.status == "ok"
    assert result.material.text.count("migrating birds") == 4
    assert [ref.asset_id for ref in result.material.images] == images
    assert len(calls) == 6 and "找到 4 张" in result.content
    assert "附上 4 张" in result.content and "有 0 张图没能加载" in result.content


@pytest.mark.parametrize(
    ("destination", "reason"),
    [
        ("/post", "redirect_failed"),
        ("http://fictional.example/end", "redirect_failed"),
        ("https://127.0.0.1/end", "blocked_address"),
    ],
)
async def test_page_redirect_checks_each_hop_before_using_previews(site, destination, reason):
    paths, calls, _, read = site

    async def redirect(request):
        return web.Response(status=302, headers={"Location": destination})

    paths["/post"] = redirect
    result = await read(url="https://fictional.example/post")
    assert result.status == "error" and result.error.code == reason
    assert [p for p, _ in calls] == ["/post"] * (4 if destination == "/post" else 1)


async def test_preview_title_only_marks_short_unavailable_body(site):
    paths, _, _, read = site
    paths["/post"] = html(
        '<meta name="twitter:title" content="A fictional title"><main>Loading…</main>'
    )
    result = await read()
    assert result.material.title == "A fictional title"
    assert "只读到了链接预览" in result.material.text


async def test_short_body_and_a_distinct_preview_are_both_kept(site):
    paths, _, _, read = site
    paths["/post"] = html(
        '<meta property="og:title" content="雁群"><meta property="og:description" content="迁徙路线">'
        "<article>观察员补充：今日已到达湿地。</article>"
    )
    result = await read()
    assert "只读到了链接预览" in result.material.text
    assert "迁徙路线" in result.material.text and "今日已到达湿地" in result.material.text


@pytest.mark.parametrize("length", [79, 80, 239, 240])
@pytest.mark.parametrize("verification", [False, True])
async def test_preview_and_verification_length_boundaries(site, length, verification):
    paths, _, _, read = site
    lead = "请完成验证" if verification else "虚构短文"
    tail = "字" * (length - len(lead) - 1)
    paths["/post"] = html(
        '<meta property="og:description" content="不同的预览描述">'
        f"<article> {lead}    {tail} </article>"
    )
    result = await read()
    if verification and length < 240:
        assert result.status == "error" and result.error.code == "needs_verification"
        return
    assert result.status == "ok"
    assert ("只读到了链接预览" in result.material.text) == (length < 80)
    assert "不同的预览描述" in result.material.text
    assert f"{lead} {tail}" in result.material.text


async def test_existing_comments_follow_article_text_for_truncation(site):
    paths, calls, _, read = site
    paths["/post"] = html(
        '<nav>导航</nav><section id="comments"><p>读者留言甲。</p></section>'
        "<article><p>正文开头。</p><aside>侧栏广告</aside>"
        '<section itemprop="comment"><p>读者留言乙。</p></section><p>正文结尾。</p></article>'
        '<div class="comment">读者留言丙。</div>'
    )
    result = await read()
    text = result.material.text
    assert (
        text.index("正文结尾")
        < text.index("读者留言甲")
        < text.index("读者留言乙")
        < text.index("读者留言丙")
    )
    assert text.count("读者留言乙") == 1 and "导航" not in text and "侧栏广告" not in text
    assert [path for path, _ in calls] == ["/post"]


async def test_body_without_text_uses_only_article_images(site):
    paths, calls, _, read = site
    paths["/post"] = html(
        '<base href="/gallery/"><img src="banner"><article><img src="art"></article>'
    )
    paths["/gallery/art"] = web.Response(body=picture())
    result = await read()
    assert len(result.material.images) == 1 and [p for p, _ in calls] == ["/post", "/gallery/art"]


async def test_multiple_preview_images_apply_their_declared_dimensions_and_type(site):
    paths, calls, _, read = site
    paths["/post"] = html(
        '<meta property="og:image" content="/pixel"><meta property="og:image:height" content="1">'
        '<meta property="og:image" content="/vector"><meta property="og:image:type" content="image/svg+xml">'
        '<meta property="og:image" content="/cover"><article>图文</article>'
    )
    paths["/cover"] = web.Response(body=picture())
    result = await read()
    assert len(result.material.images) == 1 and [p for p, _ in calls] == ["/post", "/cover"]


@pytest.mark.parametrize(("maximum", "expected"), [(0, 0), (None, 4), (20, 20)])
async def test_max_images_counts_every_candidate(site, maximum, expected):
    paths, calls, _, read = site
    paths["/post"] = html(
        "<article>图库" + "".join(f'<img src="/i{n}">' for n in range(22)) + "</article>"
    )
    for n in range(22):
        paths[f"/i{n}"] = web.Response(body=picture(number=n))
    result = await read(maximum=maximum)
    assert len(result.material.images) == expected and len(calls) == 1 + expected
    assert "找到 22 张" in result.content and f"附上 {expected} 张" in result.content
    assert f"超出上限没取 {22 - expected} 张" in result.content
    assert "有 0 张图没能加载" in result.content


async def test_failed_downloads_leave_text_and_other_images(site):
    paths, calls, blocked, read = site
    paths["/post"] = html(
        '<article>样文<img src="/good"><img src="/invalid">'
        '<img src="/large"><img src="http://127.0.0.1/denied"></article>'
    )
    paths["/good"] = web.Response(body=picture())
    paths["/invalid"] = web.Response(text="<svg/>", content_type="image/png")
    paths["/large"] = web.Response(body=picture() + bytes(2048))
    result = await read()
    assert result.status == "ok" and len(result.material.images) == 1
    assert result.material.text == "样文" and "有 3 张图没能加载（下载失败）" in result.content
    assert blocked == ["http://127.0.0.1/denied"]
    assert all(opts["timeout_s"] == 10 and "max_bytes" not in opts for _, opts in calls[1:])
    assert all(
        set(opts["headers"]["Accept"].split(", "))
        == {"image/png", "image/jpeg", "image/webp", "image/gif"}
        for _, opts in calls[1:]
    )


@pytest.mark.parametrize("page_seconds", [0, 19])
@pytest.mark.parametrize("first_batch_succeeds", [False, True])
async def test_image_downloads_share_four_slots_and_fifteen_seconds(
    site, first_batch_succeeds, page_seconds
):
    paths, calls, _, read = site
    clock = MockClock()

    async def article(request):
        clock.advance(page_seconds)
        return html("<main>图集" + "".join(f'<img src="/i{n}">' for n in range(12)) + "</main>")

    paths["/post"] = article
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    seen = []

    async def serve(request):
        index = int(request.path[2:])
        batch = index // 4
        seen.append(index)
        if len(seen) == 4 * (batch + 1):
            started[batch].set()
        await release[batch].wait()
        return web.Response(body=picture(number=index))

    for n in range(12):
        paths[f"/i{n}"] = serve
    task = asyncio.create_task(read(maximum=20, clock=clock))
    try:
        await started[0].wait()
        assert len(calls) == 5
        elapsed = 6 if first_batch_succeeds else 10
        clock.advance(elapsed)
        if first_batch_succeeds:
            release[0].set()
        await started[1].wait()
        assert len(calls) == 9
        budget = min(15, 30 - page_seconds)
        clock.advance(budget - elapsed)
        result = await task
    finally:
        for event in release:
            event.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    expected = 4 if first_batch_succeeds else 0
    assert [options["timeout_s"] for _, options in calls[1:]] == [10] * 4 + [budget - elapsed] * 4
    assert result.status == "ok" and result.material.text == "图集"
    assert len(result.material.images) == expected
    assert f"有 {12 - expected} 张图没能加载（下载失败）" in result.content


@pytest.mark.parametrize(
    "key,value,video",
    [
        ("og:video", "sample", True),
        ("og:video:url", "sample", True),
        ("og:video:secure_url", "sample", True),
        ("og:type", "video.movie", True),
        ("twitter:player", "sample", True),
        ("og:type", "article", False),
    ],
)
async def test_video_preview_hint(site, key, value, video):
    paths, _, _, read = site
    paths["/post"] = html(f'<meta property="{key}" content="{value}"><main>虚构文章</main>')
    result = await read()
    assert result.status == "ok"
    assert result.content.count("这个网页里有视频") == int(video)
    assert "core_watch_video" not in result.content


@pytest.mark.parametrize("maximum", [0, 1])
@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "GIF", "WEBP"])
async def test_extensionless_direct_image_uses_page_response(site, maximum, fmt):
    paths, calls, _, read = site
    paths["/post"] = web.Response(status=302, headers={"Location": "/opaque#fragment"})
    body = picture(fmt)
    paths["/opaque"] = web.Response(body=body, content_type="text/html")
    result = await read(maximum=maximum)
    assert result.status == "ok"
    assert result.material.url == "http://fictional.example/opaque"
    assert len(result.material.images) == maximum
    if maximum:
        assert result.material.images[0].size == len(body)
    assert [p for p, _ in calls] == ["/post", "/opaque"]


@pytest.mark.parametrize("extra", [0, 1])
async def test_direct_image_page_ceiling(site, extra):
    paths, calls, _, read = site
    body = picture().ljust(3 * 1024 * 1024 + extra, b" ")
    paths["/post"] = web.Response(body=body, content_type="application/octet-stream")
    result = await read()
    if extra:
        assert result.status == "error" and result.error.code == "too_large"
    else:
        assert result.material.images[0].size == len(body)
    assert len(calls) == 1


async def test_direct_image_rejects_svg_with_image_mime(site):
    paths, _, _, read = site
    paths["/post"] = web.Response(body=b"<svg/>", content_type="image/png")
    result = await read()
    assert result.status == "error" and result.material is None


@pytest.mark.parametrize("direct", [True, False])
async def test_quota_is_not_a_storage_failure(tmp_path, direct):
    from clytie.sdk import AssetQuotaExceeded

    ctx = FakeContext(
        "web-tools",
        root=tmp_path,
        permissions=("assets.write", "network.public"),
        config={"model": "fixture", "credential": "search_key"},
    )

    async def request(method, url, **options):
        if not direct and url.endswith("/post"):
            return HttpResponse(
                status=200,
                headers={"Content-Type": "text/html"},
                body=b'<main>fictional page text<img src="/first"><img src="/second"></main>',
            )
        return HttpResponse(
            status=200, headers={}, body=picture(number=int(url.endswith("/second")))
        )

    put = ctx.asset_writer.put

    async def limited(data, *args):
        if data == picture():
            raise AssetQuotaExceeded()
        return await put(data, *args)

    ctx.http.request = request
    ctx.asset_writer.put = limited
    plugin = load_plugin()
    await plugin.start(ctx)
    try:
        tool = plugin.create_read()
        inv = sample_invocation()
        call = ToolCall(
            tool="read_url", call_id="quota", arguments={"url": "http://fictional.example/post"}
        )
        result = await tool.execute(await tool.prepare(call, inv), inv, CancelToken())
        if direct:
            assert result.status == "error" and "无法保存" in result.content
        else:
            assert result.status == "ok" and "fictional page text" in result.material.text
            assert len(result.material.images) == 1
    finally:
        await plugin.stop()
