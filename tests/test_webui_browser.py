"""Browser smoke against loopback, using the installed Chromium and locked aiohttp."""

import asyncio
import base64
import json
import os
import secrets
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from aiohttp import ClientSession

from clytie.api.auth import APIError
from clytie.api.server import Server
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import Audit

from . import webui_fixtures as art

CID = "companion_a"
NOW = datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc)


def earlier(minutes):
    return (NOW - timedelta(minutes=minutes)).isoformat()


def plugin(pid, name, category, summary):
    return dict(
        id=pid,
        name=name,
        category=category,
        summary=summary,
        enabled=True,
        version="1.0.0",
        source="third_party",
        reason="active",
        permissions=[],
        relations=[],
        tools=[],
        services=[],
        hot_reload=True,
        config_editable=True,
        config_reason=None,
        backup=None,
    )


class FictionalAPI:
    def __init__(self):
        self.silent = self.dismissed = False
        self.limit = 3
        self.event_kinds = {"feed", "task"}
        self.running = True
        self.works = {}
        self.posts = []
        self.configured = self.schedules = False
        self.broken = {}
        self.calls = []
        self.plugins = [
            plugin("example-writer", "日常随笔", "behavior", "在合适的时候写下一天里的小事。"),
            plugin("example-clock", "作息安排", "behavior", "到了休息时间就不再主动开口。"),
            plugin("example-draw", "画一幅画", "tool", "把她的想法画成一幅画。"),
            plugin("example-read", "读文章", "tool", "阅读你发来的文章。"),
            plugin("fake-channel", "示例平台", "channel", "接收并送出消息。"),
            plugin("fake-model", "示例模型", "model", "为对话生成回复。"),
        ]
        self.plugins[0]["permissions"] = [dict(name="feed.submit", status="granted")]
        self.plugins[0]["services"] = ["example.schedule"]
        self.plugins[3]["permissions"] = [dict(name="media.inbound.read", status="pending")]
        for p, kind, why in zip(
            self.plugins[1:5],
            ["optional", "proactive", "required", "core"],
            [
                "查看作息，避开休息时间",
                "写动态时可以用，每天最多 3 次",
                "为随笔寻找素材",
                "通过本体发动态，由它发出",
            ],
        ):
            for source, target, direction in (
                (self.plugins[0], p, "out"),
                (p, self.plugins[0], "in"),
            ):
                source["relations"].append(
                    dict(
                        id=target["id"],
                        name=target["name"],
                        direction=direction,
                        enabled=True,
                        kind=kind,
                        reason=why,
                    )
                )

    async def policy(self, route, params, data):
        return route == "/silence", route.endswith("/plugins/apply"), "将改变所有伴侣的静默状态。"

    async def call(self, route, params, data, query, method):
        self.calls.append(route)
        if route == "/status":
            row = dict(
                name="示例伴侣",
                state="running" if self.running else "stopped",
                uptime=18_720,
                channels={"fake-channel": "online"},
                channel_online_since={"fake-channel": earlier(300)},
                proactive={"paused": False},
                chats={"running": 1, "queued": 0},
                tasks={"running": 1, "queued": 1},
            )
            return dict(
                now=NOW.isoformat(),
                timezone="Asia/Shanghai",
                uptime=280_800,
                companions={CID: row},
                last_backup_at=earlier(870),
                silence=dict(on=self.silent, since=earlier(2) if self.silent else None),
            )
        if route == "/silence":
            self.silent = data["on"]
            return {}
        if route == "/board":
            items = [
                dict(
                    id="a",
                    level="act",
                    kind="plugin_permission_pending",
                    companion=CID,
                    text="example-read · 有新的图片读取权限等你确认。",
                    since=earlier(72),
                    action=dict(type="plugin", plugin="example-read"),
                )
            ]
            if not self.dismissed:
                items.append(
                    dict(
                        id="b",
                        level="info",
                        kind="platform_offline",
                        companion=CID,
                        text="示例平台已恢复连接。",
                        since=earlier(120),
                        action=None,
                    )
                )
            else:
                items.append(
                    dict(
                        id="c",
                        level="act",
                        kind="model_outage",
                        companion=CID,
                        text="示例模型连接中断",
                        since=earlier(660),
                        action=dict(type="cli", command="clytie status"),
                    )
                )
            return {"items": items}
        if route == "/board/dismiss":
            assert data == {"id": "b"}
            self.dismissed = True
            return {"dismissed": True}
        if route.endswith("/self-config"):
            return dict(
                items=[],
                recent=[],
                limits=dict(
                    own_idea_per_day=1, owner_asked_per_day=10, cooldown_days=3, owner_lock_days=7
                ),
            )
        if route.endswith("/overview"):
            return dict(
                persona=True,
                appearance=True,
                model=dict(plugin="fake-model", name="示例模型"),
                last_reply_at=earlier(2),
                usage=[
                    dict(tool="paint", label="画画", used=1, limit=3),
                    dict(tool="read", label="读文章", used=4, limit=4),
                ],
                today_events=[
                    event
                    for event in [
                        dict(at=earlier(530), kind="feed", label="发出动态"),
                        dict(at=earlier(360), kind="task", label="读文章"),
                        dict(at=earlier(190), kind="task", label="画画"),
                    ]
                    if event["kind"] in self.event_kinds
                ],
                recent_tasks=[
                    dict(
                        id="task-a",
                        tool="paint",
                        label="画画",
                        scene="private",
                        requester="owner",
                        status="running",
                        started_at=earlier(2),
                        duration_seconds=120,
                    ),
                    dict(
                        id="task-b",
                        tool="read",
                        label="读文章",
                        scene="group",
                        requester="member",
                        status="ok",
                        started_at=earlier(360),
                        duration_seconds=9,
                    ),
                ],
            )
        if route.endswith("/plugins"):
            assert query == {"detail": "1"}
            return self.plugins
        if route.endswith("/panels"):
            return art.declarations(self.works, self.schedules)
        if route.endswith("/feed/recent"):
            return dict(configured=self.configured, items=self.posts)
        if route.endswith("/assets/<asset_id>"):
            assert query["size"] in {"full", "thumb"}
            return art.picture(params["asset_id"])
        if route.endswith("/<subpath>"):
            key = params["subpath"].split("/")[-1]
            if key in self.broken:
                raise APIError(*self.broken[key])
            return dict(status=200, json=art.schedule() if key == "schedule" else self.works[key])
        if route.endswith("/plugins/<pid>"):
            if params["pid"] in {"fake-channel", "fake-model"}:
                model = params["pid"] == "fake-model"
                return dict(
                    schema={"type": "object", "properties": {"note": {"type": "string"}}},
                    layers={"default": {}, "instance": {}, "companion": {}},
                    effective={},
                    fields={},
                    history=[],
                    reason="bound_config",
                    editable=False,
                    bindings=[
                        dict(
                            index=i,
                            role="model" if model else "channel",
                            effective={"note": value},
                            sources={"/note": "bound"},
                        )
                        for i, value in enumerate(
                            ["示例模型"] if model else ["示例甲", "示例乙"], start=1
                        )
                    ],
                )
            props = {
                "limit": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 7,
                    "default": 3,
                    "x-ui": {"label": "每天最多", "help": "一天最多写几篇随笔。", "unit": "篇"},
                },
                "quiet": {
                    "type": "boolean",
                    "default": True,
                    "title": "夜间安静",
                    "description": "夜里不主动发消息。",
                },
                "after": {
                    "type": "string",
                    "default": "09:00",
                    "x-ui": {"widget": "time", "label": "开始时间"},
                },
                "mode": {
                    "type": "string",
                    "enum": ["随心", "固定"],
                    "default": "随心",
                    "title": "写作方式",
                },
                "topics": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["日常"],
                    "title": "主题",
                },
                "days": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 7,
                    "default": 4,
                    "x-ui": {"widget": "week-dots", "label": "每周天数"},
                },
                "notes": {
                    "type": "string",
                    "default": "<b>按自己的心情写</b>",
                    "x-ui": {"widget": "textarea", "label": "备注"},
                },
                "range": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["08:00", "20:00"],
                    "x-ui": {"widget": "time-range", "label": "活跃时段"},
                },
                "weight": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "default": 0.5,
                    "x-ui": {"widget": "slider", "label": "频率"},
                },
            }
            defaults = {k: v["default"] for k, v in props.items()}
            return dict(
                schema={
                    "type": "object",
                    "properties": props,
                    "x-ui": {
                        "groups": [
                            {"title": "每天怎么安排", "keys": ["limit", "quiet", "after", "mode"]}
                        ]
                    },
                },
                layers={"default": defaults, "instance": {}, "companion": {}},
                effective={**defaults, "limit": self.limit},
                history=[],
                editable=True,
                reason=None,
                fields={
                    "/" + k: dict(
                        source="companion" if k == "limit" and self.limit != 3 else "default",
                        editable=True,
                        reason=None,
                    )
                    for k in props
                },
            )
        if route.endswith("/config/plugins/<pid>/plan"):
            assert data == {"changes": {"/limit": 4}, "reset": []} and params["actor"] == "webui"
            return dict(
                plan_id="preview",
                effect="hot",
                changes=[
                    dict(
                        path="/limit",
                        before=3,
                        after=4,
                        before_source="default",
                        after_source="companion",
                    )
                ],
            )
        if route.endswith("/config/apply"):
            assert data == {"plan_id": "preview"}
            self.limit = 4
            return {"result": "applied"}
        if route.endswith("/plugins/plan"):
            return {"plan_id": data["op"], "steps": [data["target"]]}
        if route.endswith("/plugins/apply"):
            if data["plan_id"] == "approve":
                self.plugins[3]["permissions"][0]["status"] = "granted"
            else:
                self.plugins[3]["enabled"] = data["plan_id"] == "enable"
            return {}
        raise AssertionError(route)


async def exercise_works(tab, backend, width):
    async def reopen():
        await tab.click('[data-page="overview"]')
        await tab.until("!q('#page-overview').hidden")
        await tab.click('[data-page="works"]')
        await tab.until("!q('#page-works').hidden")

    backend.running = False
    await reopen()
    await tab.until(
        "q('#page-works .empty').innerText.includes('她现在没有运行，启动后可以查看作品') && q('[role=tablist]').hidden"
    )
    backend.running = True
    backend.configured = True
    await tab.script("window.dispatchEvent(new HashChangeEvent('hashchange'))")
    await tab.until(
        "q('[role=tab]')?.textContent==='动态0' && q('#works-content').innerText.includes('还没有动态')"
    )
    backend.configured = False
    backend.works = art.fictional_works(earlier)
    await reopen()
    await tab.until("q('[role=tab]')?.textContent==='漫画3' && q('.comic')")
    backend.posts = art.posts(earlier)
    backend.schedules = True
    await reopen()
    await tab.until("q('[role=tab]')?.textContent==='动态4'")
    assert await tab.script(
        "[...document.querySelectorAll('[role=tab]')].map(t=>t.textContent)"
    ) == ["动态4", "漫画3", "连载3", "角色表3"]
    await tab.click("#works-tab-0")
    await tab.until(
        "q('.thumb img')?.naturalWidth && document.querySelectorAll('.daygroup').length===3"
    )
    assert await tab.script(
        "document.querySelector('#works-content').innerText.includes('已分享到 1 个群')"
    )
    await tab.capture("feed", width)
    await tab.click(".thumb")
    await tab.until("q('#viewer[open] img')?.naturalWidth")
    await tab.click("#viewer-close")
    await tab.script("""document.querySelector('#works-tab-0').dispatchEvent(
        new KeyboardEvent('keydown',{key:'ArrowRight'}))""")
    await tab.until("q('.cover img')?.naturalWidth")
    assert await tab.script("document.activeElement.id") == "works-tab-1"
    await tab.capture("comics", width)
    await tab.click(".cover")
    await tab.until(
        "q('#viewer[open] img')?.naturalWidth && document.querySelectorAll('#viewer img').length===3"
    )
    assert await tab.script(
        "[...document.querySelectorAll('#viewer img')].every(i=>i.src.endsWith('?size=full'))"
    )
    await tab.capture("viewer", width)
    # A queued close event from the first view must not clear a newly opened view.
    await tab.script("""document.querySelector('#viewer-close').click();
        document.querySelector('.cover').click();
        new Promise(resolve => document.querySelector('#viewer').addEventListener(
            'close', () => resolve(true), {once:true}))""")
    assert await tab.script("document.querySelectorAll('#viewer[open] img').length") == 3
    await tab.click("#viewer-close")
    await tab.until("!q('#viewer[open]')")
    await tab.click("#works-tab-2")
    await tab.until("q('.series .eps')")
    await tab.capture("series", width)
    await tab.click("#works-tab-3")
    await tab.until("q('.face img')?.naturalWidth")
    await tab.capture("cast", width)
    backend.broken = {"series": ("plugin_unavailable", 404), "cast": ("panel_invalid", 502)}
    backend.works["comics"]["items"][0]["images"][0] = art.MISSING
    backend.works["comics"]["items"][0]["title"] = "<b>纸页</b>"
    await reopen()
    await tab.until("q('#works-content').innerText.includes('这个面板暂时打不开')")
    await tab.click("#works-tab-2")
    await tab.until("q('#works-content').innerText.includes('暂时没有数据')")
    await tab.click("#works-tab-1")
    await tab.until(
        "q('.comic h2')?.textContent==='<b>纸页</b>' && q('.cover')?.innerText.includes('图片暂缺')"
    )
    assert await tab.script("!document.querySelector('.comic h2 b')")
    await tab.click('[data-page="overview"]')
    await tab.until("q('.tl-band') && q('.ev.todo') && q('.ev.skipped')")
    assert await tab.script("document.querySelector('.lead').textContent") == (
        "今天发了 1 条动态，完成了 2 个委托。接下来：20:40 小剧场。"
    )
    await tab.until("q('#quotas').innerText.includes('主动开口')")
    await tab.capture("overview-panels", width)
    await tab.click(".ev.todo .point")
    await tab.until("q('#message').innerText.includes('计划中')")
    await tab.click("#answer .primary")
    await tab.until("!q('dialog[open]')")
    backend.schedules = False


class Tab:
    def __init__(self, ws):
        self.ws, self.counter = ws, 0

    async def call(self, method, **params):
        self.counter += 1
        await self.ws.send_json(dict(id=self.counter, method=method, params=params))
        while True:
            msg = await self.ws.receive_json(timeout=18)
            if msg.get("id") == self.counter:
                assert "error" not in msg, msg
                return msg["result"]

    async def script(self, expression):
        result = await self.call(
            "Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True
        )
        assert "exceptionDetails" not in result, result
        return result["result"].get("value")

    async def until(self, condition):
        await self.script(
            """new Promise((resolve, reject) => {
          const q = s => document.querySelector(s);
          const timeout = setTimeout(() => reject(Error(document.body.innerText.slice(0, 900))), 9000);
          function check() {
            if ("""
            + condition
            + """) { clearTimeout(timeout); resolve(true); }
            else requestAnimationFrame(check);
          }
          check();
        })"""
        )

    async def click(self, selector):
        await self.script(f"document.querySelector({json.dumps(selector)}).click()")

    async def capture(self, page, width, *, milestone=None):
        assert await self.script("document.documentElement.scrollWidth <= innerWidth")
        assert await self.script("!document.querySelector('[style]')")
        small = await self.script("""[...document.querySelectorAll(
            'a, button, input, select, textarea, summary'
        )].filter(el => el.getClientRects().length && (el.offsetWidth < 44 || el.offsetHeight < 44))
          .map(el => [el.className, el.offsetWidth, el.offsetHeight])""")
        assert not small, (page, width, small)
        mode = os.getenv("CLYTIE_WEBUI_SCREENSHOTS")
        habits = mode in {"b20", "b20b"}
        if not mode or milestone != (mode if habits else None):
            return
        if mode == "u1b" and page not in {
            "feed",
            "comics",
            "series",
            "cast",
            "viewer",
            "overview-panels",
        }:
            return
        directory = Path(".cache") / (mode if mode == "u1b" or habits else "u1a") / "screenshots"
        directory.mkdir(parents=True, exist_ok=True)
        height = (
            940
            if page == "viewer" or habits
            else await self.script("document.documentElement.scrollHeight")
        )
        await self.call(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=1,
            mobile=False,
        )
        if not habits:
            await self.script("scrollTo(0,0)")
        await self.script("document.fonts.ready.then(() => true)")
        await self.script("""Promise.all([...document.images].filter(i=>i.getClientRects().length)
            .map(i=>{i.loading="eager"; return i.decode()})).then(()=>true)""")
        result = await self.call(
            "Page.captureScreenshot",
            format="png",
            captureBeyondViewport=True,
            clip=dict(x=0, y=await self.script("scrollY"), width=width, height=height, scale=1),
        )
        (directory / f"{page}-{width}.png").write_bytes(base64.b64decode(result["data"]))
        await self.call(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=940,
            deviceScaleFactor=1,
            mobile=False,
        )


@asynccontextmanager
async def browser(profile):
    chrome = next(
        (
            shutil.which(name)
            for name in ("google-chrome", "chromium", "chrome", "msedge")
            if shutil.which(name)
        ),
        None,
    )
    if os.name == "nt" and not chrome:
        for base, path in [
            ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
            ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
        ]:
            file = Path(os.environ[base]) / path
            if file.is_file():
                chrome = str(file)
                break
    if not chrome:
        pytest.skip("No Chromium installed. Offline page contract is checked separately.")
    process = await asyncio.create_subprocess_exec(
        chrome,
        "--headless=new",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-component-update",
        "--disable-extensions",
        "--disable-gpu",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        "--remote-debugging-port=0",
        f"--user-data-dir={profile}",
        "about:blank",
        stderr=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
    )
    try:
        while line := await process.stderr.readline():
            if b"DevTools listening on ws://127.0.0.1:" in line:
                port = int(line.split(b"127.0.0.1:")[1].split(b"/")[0])
                break
        else:
            pytest.fail("Headless Chromium did not start")
        async with ClientSession() as client:
            async with client.put(f"http://127.0.0.1:{port}/json/new?about:blank") as response:
                response.raise_for_status()
                target = await response.json()
            async with client.ws_connect(
                target["webSocketDebuggerUrl"], max_msg_size=16 * 1024**2
            ) as ws:
                yield Tab(ws)
    finally:
        if process.returncode is None:
            process.terminate()
        await process.communicate()


async def test_browser_smoke(tmp_path):
    clock, backend = MockClock(NOW), FictionalAPI()
    server = Server(tmp_path, clock, backend, Audit(tmp_path, clock), {"port": 0})
    phrase = secrets.token_urlsafe()
    server.auth.set_password(phrase)
    await server.start()
    try:
        async with browser(tmp_path / "browser") as tab:
            for width in (1280, 800):
                backend.__init__()
                await tab.call(
                    "Emulation.setDeviceMetricsOverride",
                    width=width,
                    height=940,
                    deviceScaleFactor=1,
                    mobile=False,
                )
                await tab.call("Page.navigate", url=f"http://127.0.0.1:{server.port}/")
                await tab.until("q('#login-root') && !q('#login-root').hidden")
                await tab.capture("login", width)
                await tab.script(f"document.querySelector('#password').value={json.dumps(phrase)}")
                await tab.click("#login-form button")
                await tab.until("q('#tasks .task') && q('#board .act')")
                assert await tab.script("document.querySelector('.lead').textContent") == (
                    "今天发了 1 条动态，完成了 2 个委托。"
                )
                await tab.capture("overview", width)
                if width == 1280:
                    for kinds, sentence in [
                        (set(), "今天还没有发动态，也没有委托。"),
                        ({"task"}, "今天还没有发动态，完成了 2 个委托。"),
                        ({"feed"}, "今天发了 1 条动态，还没有完成委托。"),
                    ]:
                        backend.event_kinds = kinds
                        await tab.click('[data-page="works"]')
                        await tab.until("!q('#page-works').hidden")
                        await tab.click('[data-page="overview"]')
                        await tab.until(f"q('.lead').textContent === {json.dumps(sentence)}")
                    backend.event_kinds = {"feed", "task"}
                await tab.click("#board .quiet")
                await tab.until("!q('#board .quiet')")
                assert backend.dismissed
                await tab.script("""[...document.querySelectorAll('#board button')]
                    .find(b => b.textContent === '查看状态').click()""")
                await tab.until(
                    "q('dialog[open]') && q('#message').textContent === 'clytie status'"
                )
                await tab.click("#answer .primary")
                await tab.until("!q('dialog[open]')")
                await tab.click("#silence-btn")
                await tab.until("q('dialog[open]')")
                await tab.click("#answer .primary")
                await tab.until("!q('#silence-banner').hidden")
                await tab.click('[data-page="works"]')
                await tab.until("!q('#page-works').hidden && !q('#silence-banner').hidden")

                await tab.until(
                    "!q('#page-works .empty').hidden && q('#page-works .empty').innerText.includes('还没有作品')"
                )
                await tab.click("#silence-btn")
                await tab.until("q('dialog[open]')")
                await tab.click("#answer .primary")
                await tab.until("q('#silence-banner').hidden")
                await tab.capture("works", width)
                await exercise_works(tab, backend, width)
                await tab.click('[data-page="plugins"]')
                await tab.until("q('.stepper') && q('.week i')")
                await tab.capture("plugins", width)
                assert await tab.script(
                    "document.querySelector('textarea').value.startsWith('<b>')"
                )
                await tab.script("""{
                    const field = document.querySelector('.stepper input');
                    field.value = Number(field.max) + 1;
                    field.dispatchEvent(new Event('input'));
                }""")
                await tab.until(
                    "q('.fld.bad .err')?.textContent && q('.savebar .primary').disabled"
                )
                await tab.click(".savebar .actions button")
                await tab.until("q('.savebar.clean') && q('.stepper input').value === '3'")
                await tab.click(".stepper .btn:last-child")
                await tab.click(".savebar .primary")
                await tab.until("q('dialog[open]') && q('#message').innerText.includes('/limit')")
                assert backend.limit == 3
                await tab.click("#answer .primary")
                await tab.until("q('.savebar')?.innerText.includes('已保存并生效')")
                assert backend.limit == 4
                assert (
                    await tab.script("""[...document.querySelectorAll('#plugin-detail button')]
                    .filter(b=>b.innerText==="恢复默认").map(b=>b.ariaLabel).join()""")
                    == "恢复默认 每天最多"
                )
                await tab.click('button[aria-label="恢复默认 每天最多"]')
                await tab.until(
                    """q('.stepper input').value === '3' &&
                    !q('button[aria-label="恢复默认 每天最多"]')?.offsetWidth"""
                )
                await tab.click(".savebar .actions button")
                await tab.until("q('.savebar.clean') && q('.stepper input').value === '4'")
                await tab.click(".rel-fold summary")
                await tab.until("q('.rmap-lines path')")
                await tab.capture("relations", width)
                await tab.click(".rnode")
                await tab.until(
                    "q('.rel-fold[open]') && q('#plugin-detail h2').textContent === '作息安排'"
                )
                await tab.click('[data-page="overview"]')
                await tab.until("!q('#page-overview').hidden")
                clock.advance(901)
                await tab.click("#board .act button")
                await tab.until("q('#plugin-detail .note button')")
                await tab.click("#plugin-detail .note button")
                await tab.until("q('dialog[open]')")
                await tab.click("#answer .primary")
                await tab.until("q('dialog[open]') && !q('#answer label').hidden")
                await tab.script(
                    f"document.querySelector('#answer input').value={json.dumps(phrase)}"
                )
                await tab.click("#answer .primary")
                await tab.until("q('dialog[open]') && q('#dialog-title').textContent === '已保存'")
                await tab.click("#answer .primary")
                await tab.until("q('#plugin-detail .perm-row .s-leaf')")
                assert backend.plugins[3]["permissions"][0]["status"] == "granted"
                for enabled in (False, True):
                    await tab.click("#plugin-detail .switch input")
                    await tab.until("q('dialog[open]')")
                    if not enabled:
                        await tab.until("q('#message').textContent.includes('日常随笔')")
                        await tab.until(
                            "q('#message').textContent.includes('停用后它们也会用不了')"
                        )
                    await tab.click("#answer .primary")
                    await tab.until(
                        "q('#plugin-detail .switch input')?.checked === " + json.dumps(enabled)
                    )
                    assert backend.plugins[3]["enabled"] is enabled
                await tab.script("""[...document.querySelectorAll('button.plugin')]
                    .find(b => b.innerText.includes('示例平台')).click()""")
                await tab.until("q('.binding') && q('.binding').innerText.includes('示例甲')")
                blocks = await tab.script(
                    "[...document.querySelectorAll('.binding')].map(b => b.innerText)"
                )
                assert len(blocks) == 2 and "第 1 个账号" in blocks[0]
                assert "伴侣级功能使用这一份配置" in blocks[0]
                assert "第 2 个账号" in blocks[1] and "示例乙" in blocks[1]
                assert "伴侣级功能" not in blocks[1] and "账号配置" in blocks[1]
                assert await tab.script("!document.querySelector('.binding input')")
                await tab.script("""[...document.querySelectorAll('button.plugin')]
                    .find(b => b.innerText.includes('示例模型')).click()""")
                await tab.until("q('.binding')?.innerText.includes('模型配置')")
                await tab.click("#logout")
                await tab.until("!q('#login-root').hidden")
    finally:
        await server.close()
