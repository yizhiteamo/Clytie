"""B20b 页面冒烟。沿用 U1 的临时浏览器、回环服务和虚构插件。"""

import json
import os
import secrets
import subprocess
from pathlib import Path

from clytie.api.auth import APIError
from clytie.api.server import Server
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import Audit

from .test_webui_browser import NOW, FictionalAPI, browser, earlier

PLUGIN = "example-writer"
PREFIX = f"self_config.allow.{PLUGIN}."
LIMITS = dict(own_idea_per_day=2, owner_asked_per_day=8, cooldown_days=3, owner_lock_days=6)
REASON = "想多写一点 <b>新鲜事</b>。"
RESTART = "已保存，重启伴侣后生效；现在仍按 3 运行"
FAILED = "已保存，但没能生效，现在仍按 3 运行"


class HabitsAPI(FictionalAPI):
    def __init__(self):
        super().__init__()
        self.rule = None
        self.plan = None
        self.status_note = RESTART
        self.invalid = False
        self.values = {"days": 4, "pause": [2, 3], "mode": "随心", "quiet": True, "limit": 3}
        self.adjustable = {
            "/days": dict(kind="integer", label="每周天数", range=dict(min=0, max=7)),
            "/pause": dict(kind="array", label="休息时长", range=dict(min=1, max=12)),
            "/mode": dict(kind="enum", label="写作方式", range=dict(values=["随心", "固定"])),
            "/quiet": dict(kind="boolean", label="夜间安静", range={}),
            "/hours/from": dict(
                kind="time", label="开始时间", range=dict(earliest="00:00", latest="23:59")
            ),
        }
        self.history = [
            dict(
                actor="companion",
                requested_by=who,
                at=earlier(minutes),
                reason=REASON,
                changes=[dict(path=path, before=before, after=after, before_source="default")],
            )
            for who, minutes, path, before, after in [
                ("companion", 60, "/days", 3, 4),
                ("owner", 210, "/mode", "固定", "随心"),
            ]
        ]

    async def call(self, route, params, data, query, method):
        if route.endswith("/self-config"):
            items = []
            if self.rule:
                item = dict(
                    plugin=PLUGIN,
                    plugin_name=self.plugins[0]["name"],
                    path="/days",
                    label="每周天数",
                    range=dict(min=1, max=5),
                    ask_first=True,
                )
                if self.running:
                    item["value"] = self.values["days"]
                    item["status_note"] = self.status_note
                else:
                    item["status_note"] = "已保存"
                items.append(item)
            recent = []
            for n, entry in enumerate(self.history, 1):
                change = entry["changes"][0]
                recent.append(
                    dict(
                        plugin=PLUGIN,
                        path=change["path"],
                        at=entry["at"],
                        number=n,
                        label=self.adjustable[change["path"]]["label"],
                        requested_by=entry["requested_by"],
                        before=change["before"],
                        after=change["after"],
                    )
                )
            return dict(items=items, recent=recent, limits=LIMITS)
        if route.endswith("/config/plugins/<pid>"):
            doc = await super().call(route, params, data, query, method)
            props = doc["schema"]["properties"]
            props["pause"] = dict(
                type="array",
                items=dict(type="number", minimum=1, maximum=12),
                minItems=2,
                maxItems=2,
                title="休息时长",
            )
            doc["schema"]["properties"] = {key: props[key] for key in self.values}
            doc["schema"]["properties"]["hours"] = dict(
                type="object",
                title="活跃时段",
                properties={"from": props["after"]},
                **{"x-companion": {"adjustable": True}},
            )
            doc["schema"].pop("x-ui")
            doc["effective"] = dict(self.values, hours={"from": "09:00"})
            doc["fields"]["/pause"] = doc["fields"]["/hours/from"] = dict(
                source="default", editable=True
            )
            doc["adjustable"] = {}
            for path, info in self.adjustable.items():
                if path != "/hours/from":
                    props[path[1:]]["x-companion"] = {"adjustable": True}
                last = next((h for h in self.history if h["changes"][0]["path"] == path), None)
                doc["adjustable"][path] = dict(
                    info, allow=self.rule if path == "/days" else None, last_change=last
                )
            return dict(doc, limits=LIMITS, history=self.history)
        if route.endswith("/config/plugins/<pid>/plan"):
            assert params["actor"] == "webui" and params["pid"] == PLUGIN
            self.plan = data
            if self.invalid:
                raise APIError(
                    "config_invalid",
                    result={
                        "errors": [
                            dict(
                                pointer="/self_config/allow/example-writer/~1hours~1from",
                                code="config_invalid",
                            )
                        ]
                    },
                )
            changes = [
                dict(
                    path=k,
                    before=self.values[k[1:]],
                    after=v,
                    before_source="default",
                    after_source="companion",
                )
                for k, v in data["changes"].items()
            ]
            for path, rule in data.get("self_config", {}).items():
                changes.append(
                    dict(
                        path=PREFIX + path,
                        before=self.rule if path == "/days" else None,
                        after=rule,
                    )
                )
            return dict(plan_id="review", changes=changes, effect="hot")
        if route.endswith("/config/apply"):
            assert data == {"plan_id": "review"}
            self.rule = self.plan.get("self_config", {}).get("/days", self.rule)
            self.values.update({k[1:]: v for k, v in self.plan["changes"].items()})
            return {"result": "applied"}
        return await super().call(route, params, data, query, method)


async def fill(tab, label, value):
    await tab.script(f"""{{
        const field = document.querySelector('input[aria-label="{label}"]');
        field.value = {json.dumps(value)};
        field.dispatchEvent(new Event('input', {{bubbles:true}}));
    }}""")


async def other_shapes(tab, backend):
    for label in ("写作方式", "夜间安静", "休息时长", "开始时间"):
        await tab.click(f'[aria-label="{label}的调整权限"] .adjust-enable')
    await tab.click(".adjust-choice")
    await tab.click(".habit-check:last-child .adjust-choice")
    await tab.until("q('.savebar .primary').disabled")
    await tab.click(".adjust-choice")
    await fill(tab, "休息时长最小", 1.5)
    await fill(tab, "开始时间最早", "09:00")
    await fill(tab, "开始时间最晚", "08:00")
    await tab.until("q('.savebar .primary').disabled")
    await fill(tab, "开始时间最晚", "11:00")
    backend.invalid = True
    await tab.click(".savebar .primary")
    await tab.until(
        "q('.fld.bad .lab')?.innerText.includes('开始时间') && q('.savebar .primary').disabled"
    )
    assert backend.plan == dict(
        changes={},
        reset=[],
        self_config={
            "/mode": dict(values=["随心"]),
            "/quiet": {},
            "/pause": dict(min=1.5, max=12),
            "/hours/from": dict(earliest="09:00", latest="11:00"),
        },
    )
    backend.invalid = False
    await tab.click(".savebar .actions button")
    await tab.until("q('.savebar.clean') && q('.adjust-enable')?.checked")


async def exercise(tab, backend, width):
    await tab.click('[data-page="plugins"]')
    await tab.until("q('.config .fld')")
    assert await tab.script("document.querySelectorAll('.adjust-enable').length") == 5
    assert (
        await tab.script("document.querySelector('#habits-link').innerText")
        == "还没有让她自己调整的习惯"
    )
    await tab.until("q('.lab [title]')?.innerText === '她改的'")
    assert await tab.script("document.querySelector('.lab [title]').title") == REASON
    assert await tab.script("document.querySelector('.history').innerText.includes('你让她改的')")
    await tab.script("document.querySelector('.config').scrollIntoView({block:'start'})")
    await tab.capture("before", width, milestone="b20b")
    await tab.click(".adjust-enable")
    await tab.until("q('.adjust-options:not([hidden])')")
    assert await tab.script("document.querySelector('[aria-label=每周天数最小]').value") == "0"
    await fill(tab, "每周天数最小", -1)
    await tab.until("q('.savebar .primary').disabled")
    await fill(tab, "每周天数最小", 6)
    await fill(tab, "每周天数最大", 5)
    await tab.until("q('.savebar .primary').disabled")
    await fill(tab, "每周天数最小", 1)
    await tab.click(".adjust-ask")
    await fill(tab, "休息时长第 2 项", 13)
    await tab.until("q('.savebar .primary').disabled")
    await fill(tab, "休息时长第 2 项", 3.5)
    await tab.capture("expanded", width, milestone="b20b")
    await tab.click(".savebar .primary")
    await tab.until("q('dialog[open]') && q('#message').innerText.includes('她能调整的范围')")
    assert backend.plan == dict(
        changes={"/pause": [2, 3.5]},
        reset=[],
        self_config={"/days": dict(min=1, max=5, ask_first=True)},
    )
    await tab.until(
        "q('#message').innerText.includes('1–5') && q('#message').innerText.includes('先问')"
    )
    assert backend.rule is None
    await tab.capture("review", width, milestone="b20b")
    await tab.click("#answer .primary")
    await tab.until("q('.savebar.clean') && q('.config').innerText.includes('她会先问你')")
    await tab.click('[data-page="overview"]')
    await tab.until("q('#habits-link').innerText === '她能自己调整 1 项'")
    await tab.click("#habits-link")
    await tab.until("q('#habits[open]') && q('#habits').innerText.includes('配置值 4')")
    assert await tab.script("document.querySelector('#habits-body h3').innerText") == "日常随笔"
    for text in ("每周天数", "1–5", "她自己的想法", "你让她改的", "每天 2 次", "6 天", RESTART):
        assert await tab.script(f"document.querySelector('#habits').innerText.includes('{text}')")
    await tab.capture("overview", width, milestone="b20b")
    await tab.click("#habits .link")
    await tab.until(
        "!q('#page-plugins').hidden && q('.adjust-enable')?.checked && "
        "q('.savebar')?.innerText.includes('当前配置已生效')"
    )
    await tab.click(".adjust-enable")
    await tab.click(".savebar .primary")
    await tab.until("q('dialog[open]') && q('#message').innerText.includes('取消开放')")
    assert backend.plan == dict(changes={}, reset=[], self_config={"/days": None})
    await tab.click("#cancel")
    await tab.until("!q('dialog[open]') && !q('.config').inert")
    await tab.click(".adjust-enable")
    await tab.until("q('.savebar.clean')")
    await tab.click(".history button")
    await tab.until("q('dialog[open]') && q('#message').innerText.includes('/days')")
    assert backend.plan == dict(changes={"/days": 3}, reset=[])
    await tab.click("#cancel")
    await tab.until("!q('dialog[open]') && !q('.config').inert")
    await other_shapes(tab, backend)
    backend.status_note = FAILED
    await tab.script("window.lastHabits = document.querySelector('#habits-link'); true")
    await tab.click('[data-page="overview"]')
    await tab.until("q('#habits-link') !== window.lastHabits")
    await tab.click("#habits-link")
    await tab.until(f"q('#habits[open]') && q('#habits').innerText.includes('{FAILED}')")
    await tab.click("#habits-close")
    backend.running = False
    await tab.click('[data-page="plugins"]')
    await tab.until("!q('#page-plugins').hidden")
    await tab.click('[data-page="overview"]')
    await tab.until("q('#state').innerText.includes('已停止')")
    await tab.click("#habits-link")
    await tab.until("q('#habits[open]') && q('#habits').innerText.includes('1–5')")
    assert await tab.script("!/当前值|配置值/.test(document.querySelector('#habits').innerText)")
    await tab.click("#habits-close")
    await tab.click("#logout")
    await tab.until("!q('#login-root').hidden")


async def test_self_config_browser_smoke(tmp_path):
    clock, backend = MockClock(NOW), HabitsAPI()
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
                await tab.script(f"document.querySelector('#password').value={json.dumps(phrase)}")
                await tab.click("#login-form button")
                await tab.until("q('#tasks .task')")
                await exercise(tab, backend, width)
    finally:
        await server.close()
    if os.getenv("CLYTIE_WEBUI_SCREENSHOTS") == "b20b":
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        directory = Path(".cache/b20b/screenshots")
        manifest = [
            dict(file=f"{name}-{width}.png", width=width, commit=head)
            for width in (1280, 800)
            for name in ("before", "expanded", "review", "overview")
        ]
        assert all((directory / row["file"]).is_file() for row in manifest)
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), "utf-8")
