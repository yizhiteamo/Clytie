"""B25b. Exercise the real reply loop with synthetic media and a fake fetcher."""

import asyncio
from dataclasses import replace

import pytest

from clytie.agent.video import MESSAGES, VideoService
from clytie.sdk import FetchedVideo, LinkVideoInfo, MediaTooLarge, PluginUnavailable
from clytie.sdk.types import CardPart, ForwardPart, LinkPart, TextPart

from .test_agent import event, finish
from .test_agent_materials import ARTICLE, context_text, stored, tool_round
from .test_task_ack import declare_heavy_echo, tool_turn
from .test_watch_video import TURN, WATCH, audits, setup, video

URL = "https://fictional.example/clip?v=test"
LANDING = "https://landing.example/movie?fictional"
LINK = tool_round(WATCH.name, {"url": URL})
FINAL = {"text": "fictional reply", "finish": "stop"}
FETCH = "fictional-fetch"


async def linked(tmp_path, *turns, **options):
    a, c, m, s = await setup(tmp_path, *(turns or [LINK]), fetcher=FETCH, **options)
    active, invoke = a.host.is_active, a.host.invoke
    a.host.is_active = lambda cid, pid, *args: pid == FETCH or active(cid, pid, *args)
    s.meta = LinkVideoInfo(
        url=LANDING, title="fictional-title", uploader="fictional-uploader", duration_s=80
    )
    s.calls = []
    s.fetching = asyncio.Event()
    s.wait = None
    s.issue = None

    async def fake(cid, pid, point, key, *args, **kwargs):
        if pid != FETCH:
            return await invoke(cid, pid, point, key, *args, **kwargs)
        url, token, *rest = args
        s.calls.append((kwargs["method"], url))
        if kwargs["method"] == "inspect":
            if isinstance(s.issue, Exception):
                raise s.issue
            return s.meta
        directory, s.seconds, s.maximum = rest
        s.directory = directory
        s.empty = not list(directory.iterdir())
        path = directory / "sample.mp4"
        path.write_bytes(b"fictional")
        s.fetching.set()
        if s.wait:
            await s.wait.wait()
        if s.issue == "error":
            raise ValueError("failed")
        if s.issue == "extra":
            (directory / "extra").mkdir()
        if s.issue == "link":
            (directory / "alias").hardlink_to(path)
        if s.issue == "large":
            with path.open("wb") as f:
                f.truncate(s.maximum + 1)
        return FetchedVideo(
            name="../outside.mp4" if s.issue == "outside" else path.name,
            size_bytes=1 if s.issue == "size" else path.stat().st_size,
            media_type="video/mp4",
        )

    a.host.invoke = fake
    return a, c, m, s


@pytest.mark.parametrize(
    "url", [URL[:-1], "ftp://fictional.example/test", URL + "x" * 2000, "https://other.example/"]
)
async def test_link_rejected_before_inspect(tmp_path, url):
    a, c, m, s = await linked(tmp_path, tool_round(WATCH.name, {"url": url}), daily_count=1)
    await a.receive(event(a, URL))
    await a.drain()
    assert audits(a)[0]["status"] == "link_rejected"
    assert not s.calls and a.video.remaining() > 0
    assert MESSAGES["link_rejected"] in context_text(m.requests[-1])
    await finish(a)


@pytest.mark.parametrize(
    "part",
    [
        LinkPart(url=URL, title="fictional"),
        CardPart(title="fictional", body=URL),
        ForwardPart(status="ok", messages=[{"parts": [TextPart(text="看" + URL + "。")]}]),
    ],
)
async def test_visible_link_card_forward(tmp_path, part):
    a, c, m, s = await linked(tmp_path, tool_round(WATCH.name, {"url": " " + URL + "。 "}))
    e = event(a)
    await a.receive(
        e.model_copy(update={"message": e.message.model_copy(update={"parts": [part]})})
    )
    await a.drain()
    assert s.calls == [("inspect", URL), ("fetch", URL)]
    assert audits(a)[0]["status"] == "ok"
    await finish(a)


@pytest.mark.parametrize("mode", ["source", "search", "hidden", "recall", "cut"])
async def test_material_link_visibility_and_recall(tmp_path, mode):
    a, c, m, s = await linked(tmp_path, tool_turn(), FINAL)
    item = {"title": "fictional", "text": "x" * 140 + " " + URL, "url": ARTICLE["url"]}
    if mode == "search":
        item.pop("url")
        item["sources"] = [{"url": ARTICLE["url"], "title": "fictional"}]
    if mode == "cut":
        item["text"] = "x" * (99 - len(URL)) + " " + URL + "-longer"
    await stored(a, item)
    a.clock.advance(16 * 60)
    target = ARTICLE["url"] if mode in ("source", "search") else URL
    if mode == "recall":
        recall = tool_round("core_recall_material", {"number": 1})
        recall["tool_calls"][0]["call_id"] = "recall"
        m.turns.append(recall)
    m.turns.append(tool_round(WATCH.name, {"url": target}))
    start = len(m.requests)
    await a.receive(event(a))
    await a.drain()
    assert (URL in context_text(m.requests[start])) == (mode == "cut")
    assert audits(a)[0]["status"] == ("link_rejected" if mode in {"hidden", "cut"} else "ok")
    if mode == "recall":
        assert URL in context_text(m.requests[start + 1])
    await finish(a)


@pytest.mark.parametrize("legacy", [True, False])
async def test_link_stable_tools_and_callability(tmp_path, legacy):
    a, c, m, s = await linked(tmp_path, FINAL)
    a.config["tool_scopes"] = {WATCH.name: {"group": ["owner"]}}
    if legacy:
        manifest = a.host.manifests["fake-model"]
        a.host.manifests["fake-model"] = replace(
            manifest, data={**manifest.data, "requires": {"sdk": ">=0.26,<1.0"}}
        )
    a.config["context"] = {"max_messages": 1}
    opts = {"scene": "public_group", "mention": True}
    for factory, role, text, allowed in [
        (event, "owner", "plain", False),
        (video, "owner", "clip", True),
        (event, "member", URL, False),
        (event, "owner", URL, True),
        (event, "owner", "plain", False),
    ]:
        before = len(m.requests)
        await a.receive(factory(a, text=text, role=role, **opts))
        await a.drain()
        assert len(m.requests) == before + 1
        req = m.requests[-1]
        assert (WATCH in req.tools) == (allowed or not legacy)
        if legacy:
            assert req.callable_tools is None
        else:
            assert req.tools == m.requests[0].tools
            assert (WATCH.name in req.callable_tools) == allowed
    await finish(a)


def test_watch_parameters_without_top_level_combinators():
    assert {"oneOf", "anyOf", "allOf"}.isdisjoint(WATCH.parameters)
    assert {"number", "url"}.isdisjoint(WATCH.parameters.get("required", ()))
    properties = WATCH.parameters["properties"]
    assert "和 url 只给一个" in properties["number"]["description"]
    assert "和 number 只给一个" in properties["url"]["description"]


@pytest.mark.parametrize("args", [{}, {"number": 1, "url": URL}])
async def test_link_exactly_one_argument(tmp_path, args):
    a, c, m, s = await linked(tmp_path, tool_round(WATCH.name, args))
    results = []
    execute = a.execute

    async def capture(*args, **kwargs):
        result = await execute(*args, **kwargs)
        results.append(result)
        return result

    a.execute = capture
    await a.receive(video(a, text=URL))
    await a.drain()
    [result] = results
    assert result.status == "error" and result.error.code == "invalid_arguments"
    assert not audits(a) and not s.calls and not s.taken
    assert len(m.requests) == 2
    await finish(a)


@pytest.mark.parametrize(
    "issue,status",
    [
        (PluginUnavailable("unavailable"), "fetcher_unavailable"),
        (MediaTooLarge(), "too_large"),
        (ValueError("no_video"), "no_video"),
        (ValueError("needs_login"), "needs_login"),
        (ValueError("restricted"), "restricted"),
        (ValueError("rejected"), "fetch_failed"),
        ("live", "live"),
        ("outside", "fetch_failed"),
        ("link", "fetch_failed"),
        ("error", "fetch_failed"),
        ("size", "fetch_failed"),
        ("large", "fetch_failed"),
    ],
)
async def test_link_failures_and_cleanup(tmp_path, issue, status):
    a, c, m, s = await linked(tmp_path, max_mb=1)
    s.issue = issue
    if issue == "live":
        s.meta = s.meta.model_copy(update={"is_live": True})
    await a.receive(event(a, URL))
    await a.drain()
    assert audits(a)[0]["status"] == status
    text = context_text(m.requests[-1])
    if status == "fetch_failed":
        assert "这个链接里的视频没能下载下来" in text
        assert "可能已经过期" not in text
    else:
        assert MESSAGES[status] in text
    assert not s.reads
    assert not list(a.video.folder.iterdir())
    if issue == "live":
        assert s.calls == [("inspect", URL)]
    await finish(a)


async def test_link_audit_original_site_before_inspect(tmp_path):
    a, c, m, s = await linked(tmp_path, daily_minutes=0)
    await a.receive(event(a, URL))
    await a.drain()
    [row] = audits(a)
    assert row["status"] == "daily_limit" and not s.calls
    assert row["site"] == "fictional.example" and row["source"] == "link"
    await finish(a)


@pytest.mark.parametrize("known,entries,limit", [(None, 1, 60), (40, 3, 40), (80, 1, 60)])
async def test_link_limits_audit_material_and_reuse(tmp_path, known, entries, limit):
    a, c, m, s = await linked(tmp_path, daily_minutes=1, max_seconds=75)
    s.meta = s.meta.model_copy(update={"duration_s": known, "entries": entries})
    await a.receive(event(a, URL))
    await a.drain()
    assert s.seconds == limit and s.empty and s.maximum == 200 * 1024**2
    assert s.reads[0][1] == limit and not s.directory.exists()
    [row] = audits(a)
    assert row["site"] == "fictional.example" and row["source"] == "link"
    assert row["fetch_s"] >= 0 and row["fetched_bytes"] == 9
    assert all(x not in str(row) for x in (URL, LANDING, s.meta.title, s.meta.uploader))
    text = context_text(m.requests[-1])
    assert "视频《fictional-title》，作者fictional-uploader，1分20秒" in text
    assert ("只看了第 1 个" in text) == (entries > 1)
    material = a.ledger.rows("invocation")[0]["result"]["material"]
    assert material["url"] == LANDING and material["title"] == "视频：fictional-title"
    a.clock.advance(23 * 3600)
    await a.receive(event(a))
    await a.drain()
    assert (
        "[资料1] 视频：fictional-title（landing.example，fictional-uploader，1分20秒"
        in context_text(m.requests[-1])
    )
    assert len(s.calls) == 2
    await finish(a)


@pytest.mark.parametrize("code", ["timeout", "cancelled"])
async def test_link_download_deadline_and_cancel(tmp_path, code):
    a, c, m, s = await linked(tmp_path, timeout_s=60)
    s.wait = asyncio.Event()
    trace = await a.receive(event(a, URL))
    await s.fetching.wait()
    if code == "timeout":
        a.clock.advance(60)
    else:
        a.kernel.tokens[trace].cancel("cancelled")
    await a.drain()
    assert audits(a)[0]["status"] == code and not s.directory.exists()
    await finish(a)


async def test_download_startup_and_child_directory_warning(tmp_path):
    a, c, m, s = await linked(tmp_path)
    s.issue = "extra"
    await a.receive(event(a, URL))
    await a.drain()
    assert [p.name for p in s.directory.iterdir()] == ["extra"]
    orphan = a.video.folder / ("a" * 32 + ".download")
    orphan.mkdir()
    (orphan / "sample").write_bytes(b"mock")
    service = VideoService(a)
    assert not orphan.exists() and s.directory.exists()
    assert service.cleanup_warnings == a.video.cleanup_warnings and s.directory.name in str(
        service.cleanup_warnings
    )
    await finish(a)


@pytest.mark.parametrize("limits", [{"daily_count": 1}, {"daily_minutes": 1}])
async def test_link_and_chat_share_lock_and_quota(tmp_path, limits):
    a, c, m, s = await linked(tmp_path, LINK, TURN, **limits)
    s.wait = asyncio.Event()
    await a.receive(event(a, URL))
    await s.fetching.wait()
    await a.receive(video(a))
    await a.clock.drain(500)
    assert not s.taken and a.ledger.health_counts()["tasks"]["running"] == 2
    s.wait.set()
    await a.drain()
    assert audits(a)[1]["status"] == "daily_limit" and not s.taken
    m.turns.append(LINK)
    await a.receive(event(a, URL))
    await a.drain()
    assert audits(a)[2]["status"] == "daily_limit" and len(s.calls) == 2
    await finish(a)


@pytest.mark.parametrize("mixed", [False, True])
async def test_link_heavy_task_card(tmp_path, mixed):
    a, c, m, s = await linked(tmp_path, LINK, *([tool_turn()] if mixed else []), FINAL)
    declare_heavy_echo(a)
    trace = await a.receive(event(a, URL))
    await a.drain()
    assert a.ledger.get("record", trace)["task_id"] and c.reacts
    assert len(c.sent[0].parts) == (2 if mixed else 1)
    await finish(a)


async def test_read_url_tool_result_adds_link_in_next_round(tmp_path):
    from clytie.sdk.types import ToolResult

    read = tool_round("read_url", {"url": ARTICLE["url"]})
    read["tool_calls"][0]["call_id"] = "read"
    a, c, m, s = await linked(tmp_path, read, LINK)
    execute = a.execute

    async def fake(trace, conversation, actor, call, *args, **kwargs):
        if call.tool == "read_url":
            return ToolResult(
                call_id=call.call_id,
                status="ok",
                content="虚构网页 " + URL,
                data={},
                material={**ARTICLE, "text": URL},
            )
        return await execute(trace, conversation, actor, call, *args, **kwargs)

    a.execute = fake
    await a.receive(event(a))
    await a.drain()
    assert WATCH.name not in m.requests[0].callable_tools
    assert WATCH.name in m.requests[1].callable_tools and URL in context_text(m.requests[1])
    assert s.calls == [("inspect", URL), ("fetch", URL)]
    await finish(a)


async def test_link_not_listed_when_writing_feed(tmp_path):
    from .test_feed_agent import FeedChannel, submit

    a, c, m, s = await linked(tmp_path, FINAL)
    a.kernel.delivery.channels["fake"] = FeedChannel(a.clock)
    a.config["feed"] = {
        "account": "fake",
        "scene": "public_group",
        "visibility": "public",
        "max_chars": 30,
    }
    a.kernel.delivery.feed_config = a.config["feed"]
    await submit(a, tools=True)
    await a.drain()
    assert WATCH not in m.requests[0].tools
    await finish(a)


async def test_link_ability_with_active_fetcher(tmp_path):
    from .host_helpers import enable, plugin
    from .test_agent import make_agent
    from .test_public_proxy import CONTRIBUTION, SOURCE
    from .test_video_permission import PID, install

    install(tmp_path, [])
    plugin(tmp_path, FETCH, SOURCE, contributes=CONTRIBUTION, permissions=["network.public"])
    a, c, m = await make_agent(tmp_path, changes={"video": {"reader": PID, "fetcher": FETCH}})
    for pid in (PID, FETCH):
        a.config["plugins"][pid] = {"enabled": True, "config": {}}
        await enable(a.host, pid)
    await a.receive(event(a))
    await a.drain()
    assert "能看别人发来的视频和视频链接" in context_text(m.requests[0])
    await finish(a)
