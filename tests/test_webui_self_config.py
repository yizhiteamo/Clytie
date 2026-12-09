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

from .test_webui_browser import CID, NOW, FictionalAPI, browser, earlier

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
        self.plan_error = None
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
        self.adjustable["/hours/to"] = dict(self.adjustable["/hours/from"], label="结束时间")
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
            if params["pid"] != PLUGIN:
                return doc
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
                properties={
                    "from": props["after"],
                    "to": {"type": "string", "x-ui": {"widget": "time", "label": "结束时间"}},
                },
                **{"x-companion": {"adjustable": True}},
            )
            doc["schema"].pop("x-ui")
            doc["effective"] = dict(self.values, hours={"from": "09:00", "to": "21:00"})
            for key in ("/pause", "/hours/from", "/hours/to"):
                doc["fields"][key] = dict(source="default", editable=True)
            doc["adjustable"] = {}
            for path, info in self.adjustable.items():
                if not path.startswith("/hours/"):
                    props[path[1:]]["x-companion"] = {"adjustable": True}
                last = next((h for h in self.history if h["changes"][0]["path"] == path), None)
                doc["adjustable"][path] = dict(
                    info, allow=self.rule if path == "/days" else None, last_change=last
                )
            return dict(doc, limits=LIMITS, history=self.history)
        if route.endswith("/config/plugins/<pid>/plan"):
            assert params["actor"] == "webui" and params["pid"] == PLUGIN
            self.plan = data
            if self.plan_error:
                raise self.plan_error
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


async def jump(tab, selector, label):
    await tab.click(selector)
    await tab.until(
        f"q('.self-fold[open] tr.flash td')?.innerText === '{label}' && "
        "q('tr.flash').getBoundingClientRect().top >= 0 && "
        "q('tr.flash').getBoundingClientRect().bottom < q('.savebar').getBoundingClientRect().top"
    )


async def check_range_error(tab):
    await tab.click(".self-fold summary")
    await tab.until("!q('.self-fold').open")
    await tab.click(".savebar .primary")
    await tab.until("!q('.config').inert && q('.savebar .primary')?.disabled")
    assert await tab.script("!document.querySelector('.fld.bad, .fld .err:not(:empty)')")
    await tab.until(
        "q('.self-fold[open] tr.bad.flash td')?.innerText === '活跃时段 · 开始时间' && "
        "q('tr.bad .err').innerText && q('tr.bad').getBoundingClientRect().top >= 0 && "
        "q('tr.bad').getBoundingClientRect().bottom < q('.savebar').getBoundingClientRect().top"
    )


async def other_shapes(tab, backend, width):
    await tab.click(".self-fold summary")
    for label in ("写作方式", "夜间安静", "休息时长", "活跃时段 · 开始时间"):
        await tab.click(f'[aria-label="{label}的调整权限"] .adjust-enable')
    await tab.until("q('.self-fold summary').innerText.includes('已开放 5 项')")
    assert await tab.script(
        "[...document.querySelectorAll('.she:not([hidden])')].map(b => b.innerText)"
    ) == [
        "她可调 1–5 · 先问",
        "她可调",
        "她可调",
        "她可调",
        "开始时间：她可调",
    ]
    await tab.click('[aria-label="活跃时段 · 结束时间的调整权限"] .adjust-enable')
    await tab.click('[aria-label="活跃时段 · 结束时间的调整权限"] .adjust-ask')
    await tab.click(".self-fold summary")
    await tab.until("q('legend .she:last-child').innerText === '结束时间：她可调 · 先问'")
    await tab.script("document.querySelector('.self-fold').scrollIntoView({block:'center'})")
    await tab.capture("labels", width, milestone="b20b")
    await jump(tab, "legend .she:last-child", "活跃时段 · 结束时间")
    await tab.click('[aria-label="活跃时段 · 结束时间的调整权限"] .adjust-enable')
    await jump(tab, "legend .she:not([hidden])", "活跃时段 · 开始时间")
    await tab.click(".adjust-choice")
    await tab.click(".habit-check:last-child .adjust-choice")
    await tab.until("q('.savebar .primary').disabled")
    await tab.click(".adjust-choice")
    await fill(tab, "休息时长最小", 1.5)
    await fill(tab, "活跃时段 · 开始时间最早", "09:00")
    await fill(tab, "活跃时段 · 开始时间最晚", "08:00")
    await tab.until("q('.savebar .primary').disabled")
    await fill(tab, "活跃时段 · 开始时间最晚", "11:00")
    path = "/hours/from"
    backend.plan_error = APIError(
        "config_invalid",
        result={
            "path": path,
            "errors": [
                dict(
                    file=f"companions/{CID}/companion.yaml",
                    pointer=f"/self_config/allow/{PLUGIN}/~1hours~1from",
                    code="config_invalid",
                )
            ],
        },
    )
    await check_range_error(tab)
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
    # The same leaf is now submitted both as a value and as a permission.
    await fill(tab, "开始时间", "10:00")
    backend.plan_error = APIError("config_not_editable", result={"path": path})
    await check_range_error(tab)
    assert backend.plan["changes"] == {path: "10:00"}
    assert path in backend.plan["self_config"]

    await fill(tab, "开始时间", "10:30")
    backend.plan_error = APIError(
        "config_not_editable", result={"path": path, "reason": "readonly"}
    )
    await tab.click(".self-fold summary")
    await tab.click(".savebar .primary")
    await tab.until("q('.fld.bad .lab')?.innerText.includes('开始时间') && !q('.config').inert")
    assert await tab.script("!document.querySelector('tr.bad, .self-fold[open]')")
    backend.plan_error = None
    await tab.click(".savebar .actions button")
    await tab.until("q('.savebar.clean') && q('.adjust-enable')?.checked")


async def exercise(tab, backend, width):
    await tab.click('[data-page="plugins"]')
    await tab.until("q('.config .fld')")
    assert await tab.script(
        "!document.querySelector('.fld .adjust-enable, .she:not([hidden]), .self-fold[open]')"
    )
    assert await tab.script(
        "[...document.querySelectorAll('.self-fold tbody tr')].map(r => r.cells[0].textContent)"
    ) == [
        "每周天数",
        "休息时长",
        "写作方式",
        "夜间安静",
        "活跃时段 · 开始时间",
        "活跃时段 · 结束时间",
    ]
    await tab.until("q('.self-fold summary').innerText.includes('可以开放 6 项 · 已开放 0 项')")
    assert (
        await tab.script("document.querySelector('#habits-link').innerText")
        == "还没有让她自己调整的习惯"
    )
    await tab.until("q('.lab [title]')?.innerText === '她改的'")
    assert await tab.script("document.querySelector('.lab [title]').title") == REASON
    assert await tab.script("document.querySelector('.history').innerText.includes('你让她改的')")
    await tab.script("document.querySelector('.config').scrollIntoView({block:'start'})")
    await tab.capture("before", width, milestone="b20b")
    await tab.script("document.querySelector('.self-fold').scrollIntoView({block:'center'})")
    await tab.capture("collapsed", width, milestone="b20b")
    await tab.click(".self-fold summary")
    await tab.until("q('.self-fold[open]') && !q('tr .adjust-ask')?.getClientRects().length")
    await tab.click(".adjust-enable")
    await tab.until("q('.self-fold tr.changed .adjust-ask')?.getClientRects().length")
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
    await tab.until(
        "q('.savebar').innerText.includes('有 2 项修改还没保存') && "
        "q('.self-fold tr:nth-child(2) .cv').innerText === '2、3.5' && "
        "q('.lab .she').innerText === '她可调 1–5 · 先问'"
    )
    await tab.script("document.querySelector('.self-fold').scrollIntoView({block:'center'})")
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
    await tab.until("q('.savebar.clean') && q('.lab .she')?.innerText === '她可调 1–5 · 先问'")
    await tab.until(
        "!q('.self-fold').open && q('.self-fold summary').innerText.includes('已开放 1 项')"
    )
    await tab.script("document.querySelector('.config').scrollIntoView({block:'start'})")
    await tab.capture("saved", width, milestone="b20b")
    await jump(tab, ".lab .she", "每周天数")
    await tab.capture("tag", width, milestone="b20b")
    await tab.until("!q('tr.flash')")
    await fill(tab, "每周天数", 6)
    await tab.click(".adjust-ask")
    await tab.until(
        "q('tr.changed .cv').textContent === '6' && q('.she').innerText === '她可调 1–5'"
    )
    await tab.click(".savebar .actions button")
    await tab.until(
        "q('.savebar.clean') && !q('tr.changed') && q('.adjust-ask')?.checked && "
        "q('.cv').textContent === '4' && q('.she').innerText === '她可调 1–5 · 先问'"
    )
    await tab.click('[data-page="overview"]')
    await tab.until("q('#habits-link').innerText === '她能自己调整 1 项'")
    await tab.click("#habits-link")
    await tab.until("q('#habits[open]') && q('#habits').innerText.includes('配置值 4')")
    assert await tab.script("document.querySelector('#habits-body h3').innerText") == "日常随笔"
    for text in ("每周天数", "1–5", "她自己的想法", "你让她改的", "每天 2 次", "6 天", RESTART):
        assert await tab.script(f"document.querySelector('#habits').innerText.includes('{text}')")
    await tab.capture("overview", width, milestone="b20b")
    await jump(tab, "#habits .link", "每周天数")
    await tab.capture("settings", width, milestone="b20b")
    await tab.until(
        "!q('#page-plugins').hidden && q('.adjust-enable')?.checked && "
        "q('.savebar')?.innerText.includes('当前配置已生效')"
    )
    await tab.click(".adjust-enable")
    await tab.until("!q('.she:not([hidden])') && q('tr.changed .cv').textContent === '4'")
    await tab.click(".savebar .primary")
    await tab.until("q('dialog[open]') && q('#message').innerText.includes('取消开放')")
    assert backend.plan == dict(changes={}, reset=[], self_config={"/days": None})
    await tab.click("#cancel")
    await tab.until("!q('dialog[open]') && !q('.config').inert")
    await tab.click(".adjust-enable")
    await tab.until("q('.she').innerText === '她可调 0–7' && !q('.adjust-ask').checked")
    await tab.click(".savebar .actions button")
    await tab.until("q('.savebar.clean') && q('.adjust-ask')?.checked")
    await tab.click(".history button")
    await tab.until("q('dialog[open]') && q('#message').innerText.includes('/days')")
    assert backend.plan == dict(changes={"/days": 3}, reset=[])
    await tab.click("#cancel")
    await tab.until("!q('dialog[open]') && !q('.config').inert")
    await other_shapes(tab, backend, width)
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
    await tab.script("window.lastConfig = document.querySelector('.config'); true")
    await tab.click('[data-page="plugins"]')
    await tab.until("q('.config') !== window.lastConfig && q('.adjust-enable')?.checked")
    await tab.click(".self-fold summary")
    await tab.click(".adjust-enable")
    await tab.click(".savebar .primary")
    await tab.until("q('dialog[open]') && q('#message').innerText.includes('取消开放')")
    await tab.click("#answer .primary")
    await tab.until(
        "q('.savebar.clean') && !q('.she:not([hidden])') && !q('.adjust-enable')?.checked"
    )
    assert backend.rule is None and backend.values["days"] == 4
    await tab.click("#plugin-list .plugin:nth-of-type(2)")
    await tab.until("q('#plugin-detail h2')?.innerText === '作息安排' && q('.config .fld')")
    assert await tab.script("!document.querySelector('.self-fold, .she')")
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
            for name in (
                "before",
                "collapsed",
                "expanded",
                "review",
                "saved",
                "labels",
                "tag",
                "overview",
                "settings",
            )
        ]
        assert all((directory / row["file"]).is_file() for row in manifest)
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), "utf-8")
