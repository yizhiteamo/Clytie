"""U1a local transport and the page shell. Never open a real browser here."""

import json
import re
import secrets
import webbrowser
from pathlib import Path

import jsonschema
import pytest
from aiohttp import ClientSession, CookieJar
from yarl import URL

from clytie.api.server import Server
from clytie.cli import main
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import Audit, write

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "src/clytie/webui"


class Backend:
    async def policy(self, *args):
        return False, False, ""

    async def call(self, route, params, data, query, method):
        return params


@pytest.fixture
async def loopback(tmp_path):
    clock = MockClock()
    server = Server(tmp_path, clock, Backend(), Audit(tmp_path, clock), {"port": 0})
    await server.start()
    try:
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:
            yield server, client, f"http://127.0.0.1:{server.port}"
    finally:
        await server.close()


def secured(response):
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'"
    )
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


async def test_static_files_and_rejections(loopback, tmp_path, monkeypatch):
    _, client, url = loopback
    async with client.get(url) as page:
        assert page.status == 200
        assert await page.read() == (UI / "index.html").read_bytes()
        secured(page)
    from clytie.api import static

    assets = tmp_path / "assets"
    assets.mkdir()
    monkeypatch.setattr(static, "ROOT", assets)
    (tmp_path / "other.js").write_bytes(b"private")
    (assets / "data.json").write_bytes(b"private")
    for ext, mime in {
        "html": "text/html",
        "css": "text/css",
        "js": "text/javascript",
        "svg": "image/svg+xml",
        "woff2": "font/woff2",
    }.items():
        (assets / f"test.{ext}").write_bytes(b"visible")
        async with client.get(f"{url}/ui/test.{ext}") as r:
            assert r.status == 200 and r.content_type == mime
            assert await r.read() == b"visible"
            secured(r)
    for path in (
        "../other.js",
        "%2e%2e/other.js",
        "%5Ctest.js",
        "/test.js",
        "C:/test.js",
        "%2ftest.js",
        "data.json",
        "missing.js",
        "./test.js",
        "test.js%00",
    ):
        async with client.get(URL(url + "/ui/" + path, encoded=True)) as r:
            assert r.status == 404, path
            secured(r)
    for path in ("/", "/ui/test.css"):
        for headers in ({"Host": "outside.invalid"}, {"Origin": "https://outside.invalid"}):
            async with client.get(url + path, headers=headers) as r:
                assert r.status == 403
                secured(r)


async def test_static_rejects_symlink(loopback, tmp_path, monkeypatch):
    from clytie.api import static

    _, client, url = loopback
    monkeypatch.setattr(static, "ROOT", tmp_path)
    (tmp_path / "source.js").write_bytes(b"secret")
    try:
        (tmp_path / "link.js").symlink_to(tmp_path / "source.js")
    except OSError:
        pytest.skip("symlinks unavailable")
    async with client.get(url + "/ui/link.js") as r:
        assert r.status == 404
        secured(r)


async def test_cookie_session_refresh_and_actor(loopback):
    server, client, origin = loopback
    url = origin + "/api/v1"
    bearer = {}
    bearer["Authorization"] = "Bearer " + server.auth.token
    phrase = secrets.token_urlsafe()
    credentials = {}
    credentials["password"] = phrase
    server.auth.set_password(phrase)
    for headers in ({}, bearer):
        async with client.get(url + "/auth/session", headers=headers) as r:
            assert r.status == 401
    async with client.post(url + "/auth/login", json=credentials) as r:
        original = (await r.json())["result"]
    async with client.get(url + "/auth/session") as r:
        session = (await r.json())["result"]
        jsonschema.validate(session, json.loads((ROOT / "schemas/api/session.json").read_bytes()))
        assert session["csrf"] == original["csrf"]
        assert session["reauth_until"] == server.clock.now().timestamp() + 900
        secured(r)
    csrf = {"X-Clytie-CSRF": session["csrf"]}
    for headers, actor in ((csrf, "webui"), (bearer, "cli")):
        for path in ("config/plugins/test/plan", "config/apply"):
            async with client.post(
                url + "/companions/companion_a/" + path, headers=headers, json={"actor": "forged"}
            ) as r:
                assert (await r.json())["result"]["actor"] == actor
    async with client.post(url + "/auth/logout", headers=csrf) as r:
        assert r.status == 200
    async with client.get(url + "/auth/session") as r:
        assert r.status == 401


def test_webui_open(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    args = ["webui", "open", "--home", str(tmp_path)]
    assert main(args) == 3
    monkeypatch.setattr("clytie.supervisor.entry.status", lambda home: {"running": True})
    for invalid in ("1@outside.invalid", True, 0, 2**16):
        write(tmp_path / "run/api.json", dict(port=invalid))
        assert main(args) == 3
    write(tmp_path / "run/api.json", dict(port=8766))
    assert main(args) == 0
    assert opened == ["http://127.0.0.1:8766/"]


def test_offline_page_structure():
    html = (UI / "index.html").read_text("utf-8")
    for name in (
        "login-form",
        "page-overview",
        "page-plugins",
        "page-works",
        "silence-banner",
        "board",
        "plugin-list",
        "plugin-detail",
        "rough",
        "deckle",
        "bleed",
    ):
        assert f'id="{name}"' in html
    assert "还没有作品。启用会画图或发动态的插件后，作品会出现在这里" in html
    assert not re.search(r"<script\b(?![^>]*\bsrc=)|<script\b[^>]*>\s*[^<\s]|<style\b", html, re.I)
    for file in UI.iterdir():
        if file.suffix not in {".js", ".css", ".html", ".svg"}:
            continue
        source = file.read_text("utf-8")
        assert not re.search(
            r"https?://(?!127\.0\.0\.1[:/]|localhost[:/])|(?:src|href)=['\"]//", source
        )
        assert not re.search(r"\s(?:on[a-z]+|style)\s*=", source, re.I)
        assert not re.search(
            r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|/feed/recent|/assets/", source
        )
    for asset in re.findall(r'(?:src|href)="/ui/([^"]+)"', html):
        assert (UI / asset).is_file()
