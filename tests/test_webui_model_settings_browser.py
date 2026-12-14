"""Model settings and reply notices in Chromium against a fictional loopback API."""

import json
import secrets

from clytie.api.server import Server
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import Audit

from .test_webui_browser import NOW, FictionalAPI, browser, earlier, plugin


def field(path, label, value, suggestions=(), choices=(), indices=()):
    return dict(
        path=path,
        label=label,
        value=value,
        source="companion",
        editable=True,
        resettable=True,
        reason=None,
        suggestions=list(suggestions),
        enum=list(choices),
        indices=list(indices),
    )


class SettingsAPI(FictionalAPI):
    def __init__(self):
        super().__init__()
        self.plugins.append(plugin("core", "core", "tool", "示例插件"))
        self.generated = 0
        self.plans = []
        self.applied = []
        self.notices = dict(
            source="generated",
            network_wait_private="示例等待提示",
            fallback_private="示例失败提示",
            sources=dict(
                source="companion", network_wait_private="companion", fallback_private="default"
            ),
            candidates=dict(network_wait=["示例候选"], fallback=[]),
            generated_at=earlier(7),
            persona_changed=True,
            model_changed=False,
        )

    @staticmethod
    def plan_items(data):
        groups = {}
        for path in [*data["changes"], *data["reset"]]:
            pid = path.split("/")[2] if path.startswith("/plugins/") else None
            groups.setdefault(pid, []).append(
                dict(
                    path=path,
                    before="示例旧值",
                    after=data["changes"].get(path, "示例继承值"),
                    before_source="companion",
                    after_source="instance" if path in data["reset"] else "companion",
                )
            )
        return [
            dict(
                target="plugin" if pid else "core",
                id=pid,
                result="hot" if pid else "restart",
                changes=changes,
            )
            for pid, changes in groups.items()
        ]

    async def call(self, route, params, data, query, method):
        if route.endswith("/models"):
            model = "example-custom"
            rows = []
            for kind, purpose, path in [
                ("chat", "聊天", "/model"),
                ("attention", "轻量判断", "/attention/judge/model"),
                ("recollect", "回想", "/memory/recollect/model"),
            ]:
                rows.append(
                    dict(
                        kind=kind,
                        purpose=purpose,
                        path=path,
                        follow_chat=kind == "attention",
                        source="default" if kind == "attention" else "companion",
                        plugin_id="fake-model",
                        effect="restart_required",
                        fields=[field(path + "/config/model", "模型名", model, ["example-a"])],
                    )
                )
            rows.append(
                dict(
                    kind="plugin",
                    purpose="画图",
                    plugin_id="example-draw",
                    effect="hot",
                    fields=[
                        field(
                            "/plugins/example-draw/config/backends/0/quality",
                            "质量",
                            "medium",
                            choices=["medium", "high"],
                            indices=[0],
                        )
                    ],
                )
            )
            rows.append(
                dict(
                    kind="plugin",
                    purpose="配色",
                    plugin_id="core",
                    effect="hot",
                    fields=[
                        field(
                            "/plugins/core/config/palette",
                            "配色模型",
                            "example-palette",
                            ["example-new"],
                        )
                    ],
                )
            )
            rows.append(
                dict(
                    kind="transcriber",
                    purpose="转写",
                    path="/audio/transcriber",
                    plugin_id=None,
                    source="default",
                    effect="restart_required",
                    fields=[],
                )
            )
            rows.append(
                dict(
                    kind="video_reader",
                    purpose="看视频",
                    path="/video/reader",
                    plugin_id=None,
                    daily_minutes=120,
                    source="default",
                    effect="restart_required",
                    fields=[],
                )
            )
            return dict(
                rows=rows,
                video_fetchers=[dict(id="example-fetch", name="虚构取视频", enabled=True)],
                video_readers=[
                    dict(
                        id="example-video",
                        name="示例视频",
                        enabled=True,
                        reason=None,
                        effect="restart_required",
                        fields=[
                            field("/plugins/example-video/config/model", "视频模型", "example-v")
                        ],
                    )
                ],
                chat_plugin="fake-model",
                transcribers=[
                    dict(
                        id="example-speech",
                        name="示例转写",
                        enabled=True,
                        reason=None,
                        effect="hot",
                        fields=[
                            field(
                                "/plugins/example-speech/config/model",
                                "转写模型",
                                "example-speech-a",
                            )
                        ],
                    )
                ],
            )
        if route.endswith("/config/models/plan") or route.endswith("/config/replies/plan"):
            self.plans.append(data)
            items = self.plan_items(data)
            return dict(
                plan_id=str(len(self.plans)),
                effect="restart",
                items=items,
                messages=["换模型会影响回复的质量、速度和费用。"] if "/models/" in route else [],
            )
        if route.endswith("/config/apply"):
            plan = self.plans[int(data["plan_id"]) - 1]
            self.applied.append(plan)
            for key, value in plan["changes"].items():
                if key.startswith("/replies/"):
                    self.notices[key.split("/")[-1]] = value
            items = self.plan_items(plan)
            for item in items:
                item["result"] = (
                    "restart_required"
                    if item["target"] == "core"
                    else "saved_not_applied"
                    if item["id"] == "example-draw"
                    else "applied"
                )
            return dict(
                result="saved_not_applied" if len(items) > 1 else items[0]["result"], items=items
            )
        if route.endswith("/replies/notices"):
            return self.notices
        if route.endswith("/replies/notices/generate"):
            assert self.running and not data
            self.generated += 1
            self.notices["candidates"]["fallback"] = ["新的示例候选"]
            return {}
        return await super().call(route, params, data, query, method)


async def choose(tab, label, value):
    await tab.script(
        "(() => { const s=document.querySelector("
        + json.dumps(f'select[aria-label="{label}"]')
        + "); s.value="
        + json.dumps(value)
        + "; s.dispatchEvent(new Event('change')); })()"
    )


async def check_layout(tab, page):
    for width in (1280, 800):
        await tab.call(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=940,
            deviceScaleFactor=1,
            mobile=False,
        )
        await tab.capture(page, width, milestone="u1c")


async def test_model_settings_and_notice_confirmation(tmp_path):
    clock, backend = MockClock(NOW), SettingsAPI()
    server = Server(tmp_path, clock, backend, Audit(tmp_path, clock), {"port": 0})
    phrase = secrets.token_urlsafe()
    server.auth.set_password(phrase)
    await server.start()
    try:
        async with browser(tmp_path / "browser") as tab:
            await tab.call("Page.navigate", url=f"http://127.0.0.1:{server.port}/")
            await tab.until("q('#login-root') && !q('#login-root').hidden")
            await tab.script(f"document.querySelector('#password').value={json.dumps(phrase)}")
            await tab.click("#login-form button")
            await tab.until("q('#tasks .task')")
            await tab.click('[data-page="plugins"]')
            await tab.until("q('.stepper')")
            await tab.click('[data-page-setting="models"]')
            await tab.until("q('#plugin-detail legend')?.textContent === '聊天'")
            assert await tab.script("""[...document.querySelector('select[aria-label="模型名"]').options]
                .map(o => o.text)""") == ["example-a", "example-custom", "其他（手填）"]
            assert await tab.script("""[...document.querySelector('select[aria-label="质量"]').options]
                .map(o => o.text)""") == ["medium", "high"]
            assert await tab.script(
                "document.querySelector('#plugin-detail').innerText.includes('第 1 个（先用）')"
            )
            await check_layout(tab, "models")
            await choose(tab, "轻量判断模型来源", "separate")
            await tab.script("""document.querySelector('select[aria-label="回想模型来源"]')
                .closest("fieldset").querySelector('button[aria-label="恢复默认 模型名"]').click()""")
            await choose(tab, "回想模型来源", "follow")
            await choose(tab, "转写插件", "example-speech")
            await choose(tab, "看视频插件", "example-video")
            await tab.until("q('select[aria-label=视频模型]')")
            await choose(tab, "看视频插件", "")
            await tab.until("!q('select[aria-label=视频模型]')")
            await choose(tab, "看视频插件", "example-video")
            await tab.script("""{
                const row = document.querySelector('select[aria-label="看视频插件"]').closest("fieldset");
                row.querySelector('input[type="checkbox"]').click();
                const input = row.querySelector('input[type="number"]');
                input.value="0"; input.dispatchEvent(new Event("input"));
            }""")
            await tab.click('button[aria-label="恢复默认 质量"]')
            await choose(tab, "配色模型", "example-new")
            await tab.script("""{
                const row = document.querySelector('select[aria-label="轻量判断模型来源"]').closest("fieldset");
                const field = row.querySelector('select[aria-label="模型名"]');
                field.value="example-a"; field.dispatchEvent(new Event("change"));
            }""")
            await tab.until("q('select[aria-label=转写模型]')")
            await choose(tab, "模型名", "")
            await tab.script("""{
                const input = document.querySelector('input[aria-label="模型名（手填）"]');
                input.value="example-new"; input.dispatchEvent(new Event("input"));
            }""")
            await tab.click(".savebar .primary")
            await tab.until("q('dialog[open]') && q('#message').textContent.includes('速度和费用')")
            assert (
                await tab.script("document.querySelector('#dialog-title').textContent")
                == "核对修改 · 重启后生效"
            )
            summary = await tab.script("document.querySelector('#message').textContent")
            assert "本体 · 重启后生效" in summary
            assert "插件 core · 立即加载\n/plugins/core/config/palette" in summary
            assert "画一幅画 · 立即加载\n/plugins/example-draw/config/backends/0/quality" in summary
            assert "示例继承值" in summary
            assert backend.plans[-1] == dict(
                changes={
                    "/model/config/model": "example-new",
                    "/attention/judge/model/plugin": "fake-model",
                    "/audio/transcriber": "example-speech",
                    "/video/reader": "example-video",
                    "/video/fetcher": "example-fetch",
                    "/video/daily_minutes": 0,
                    "/memory/recollect/model": None,
                    "/attention/judge/model/config/model": "example-a",
                    "/plugins/core/config/palette": "example-new",
                },
                reset=["/plugins/example-draw/config/backends/0/quality"],
            )
            await tab.click("#answer .primary")
            await tab.until(
                "!q('dialog[open]') && q('.savebar')?.innerText.startsWith('配置已保存，有插件加载失败。')"
            )
            result = await tab.script("document.querySelector('.savebar').innerText")
            assert "本体 · 已保存，重启伴侣后生效" in result
            assert "插件 core · 已保存并生效" in result
            assert "画一幅画 · 已保存，但加载失败" in result
            await tab.click('[data-page-setting="replies"]')
            await tab.until("q('select[aria-label=回复提示来源]')?.value === 'generated'")
            detail = await tab.script("document.querySelector('#plugin-detail').innerText")
            assert all(
                s in detail for s in ("生成时间", "下次重启会重新生成", "示例候选", "本体默认")
            )
            await check_layout(tab, "replies")
            await tab.script("""{
                const field = document.querySelector('textarea');
                field.value = '🌼'.repeat(201);
                field.dispatchEvent(new Event('input'));
            }""")
            await tab.until(
                "q('.savebar .primary').disabled && q('.config').innerText.includes('201 / 200')"
            )
            await tab.click('button[aria-label="恢复默认 断网时（会补回）"]')
            await tab.click(".savebar .primary")
            await tab.until("q('dialog[open]')")
            assert backend.plans[-1] == {"changes": {}, "reset": ["/replies/network_wait_private"]}
            await tab.click("#cancel")
            await tab.until("!q('dialog[open]') && !q('.savebar').inert")
            await tab.click(".savebar .actions button")
            await tab.until("q('.savebar.clean')")
            await tab.click(".history .link")
            await tab.until(
                "q('dialog[open]') && q('#message').textContent.includes('之后固定用你选的这句')"
            )
            assert backend.plans[-1] == dict(
                changes={
                    "/replies/network_wait_private": "示例候选",
                    "/replies/source": "custom",
                },
                reset=[],
            )
            await tab.click("#answer .primary")
            await tab.until(
                "!q('dialog[open]') && q('select[aria-label=回复提示来源]')?.value === 'custom'"
            )
            assert backend.applied[-1] == backend.plans[-1]
            await tab.click(".history .btn")
            await tab.until(
                "q('dialog[open]') && q('#message').textContent.includes('会调用一次聊天模型')"
            )
            assert not backend.generated
            await tab.click("#cancel")
            await tab.until("!q('dialog[open]') && !q('.history .btn').disabled")
            assert not backend.generated
            await tab.click(".history .btn")
            await tab.until("q('dialog[open]')")
            await tab.click("#answer .primary")
            await tab.until(
                "!q('dialog[open]') && q('.history').innerText.includes('新的示例候选')"
            )
            assert backend.generated == 1
            backend.running = False
            await tab.click('[data-page="overview"]')
            await tab.until("!q('#page-overview').hidden")
            await tab.click('[data-page="plugins"]')
            await tab.until(
                "q('.history .btn')?.disabled && q('.history').innerText.includes('伴侣没有运行')"
            )
            assert backend.generated == 1
    finally:
        await server.close()
