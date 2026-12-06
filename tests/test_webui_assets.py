"""Read fictional registered images over the authenticated loopback API."""

import asyncio
import base64
import os
import secrets
from io import BytesIO

import pytest
from aiohttp import ClientSession, CookieJar
from PIL import Image

from clytie.api import webui_assets
from clytie.api.management import Management
from clytie.api.server import Server
from clytie.appearance import AppearanceFiles
from clytie.assets import AssetStore
from clytie.sdk.testing import MockClock
from clytie.supervisor.common import Audit
from clytie.supervisor.service import Supervisor

CID = "companion_a"
OTHER = "companion_b"


def picture(fmt="PNG", size=(360, 720), color="red"):
    output = BytesIO()
    with Image.new("RGB", size, color) as image:
        image.save(output, fmt)
    return output.getvalue()


@pytest.fixture
async def images(tmp_path):
    clock = MockClock()
    api = Management(Supervisor(tmp_path, [CID, OTHER], None, clock), None)
    api.svc.rows = {cid: {"state": "running"} for cid in api.svc.companions}
    server = Server(tmp_path, clock, api, Audit(tmp_path, clock), {"port": 0})
    await server.start()
    try:
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:
            client.headers["Authorization"] = "Bearer " + server.auth.token
            yield (
                AssetStore(tmp_path, clock),
                client,
                f"http://127.0.0.1:{server.port}/api/v1",
                server,
            )
    finally:
        await server.close()


def url(base, asset_id, cid=CID):
    return f"{base}/companions/{cid}/assets/{asset_id}"


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
async def test_full_and_thumbnail_bytes_and_headers(images, fmt):
    store, client, base, _ = images
    data = picture(fmt)
    mime = "image/" + fmt.lower()
    ref = await store.put(CID, data, mime, "fake-tool")
    for size in ("full", "thumb"):
        async with client.get(url(base, ref.asset_id), params={"size": size}) as response:
            assert response.status == 200
            assert response.headers["Content-Disposition"] == "inline"
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["Cache-Control"] == f"private, max-age={86_400}"
            assert response.headers["Vary"] == "Cookie, Authorization"
            assert response.headers["Referrer-Policy"] == "no-referrer"
            assert "default-src 'none'" in response.headers["Content-Security-Policy"]
            body = await response.read()
            if size == "full":
                assert response.content_type == mime
                assert body == data
            else:
                with Image.open(BytesIO(body)) as image:
                    assert image.size == (320, 640)
                    assert response.content_type == Image.MIME[image.format]


async def test_image_login_origin_and_query(images):
    store, client, base, server = images
    ref = await store.put(CID, picture(), "image/png", "fake-tool")
    endpoint = url(base, ref.asset_id)
    del client.headers["Authorization"]
    async with client.get(endpoint + "?size=full") as response:
        assert response.status == 401
        assert response.headers["Cache-Control"] == "no-store"
    phrase = secrets.token_urlsafe()
    server.auth.set_password(phrase)
    credentials = {}
    credentials["password"] = phrase
    async with client.post(base + "/auth/login", json=credentials) as response:
        assert response.status == 200
    async with client.get(endpoint + "?size=full") as response:
        assert response.status == 200
        assert response.cookies["clytie_session"]["httponly"]
    for headers in ({"Host": "outside.invalid"}, {"Origin": "https://outside.invalid"}):
        async with client.get(endpoint + "?size=full", headers=headers) as response:
            assert response.status == 403
    for query in ("", "?size=large", "?size=thumb&size=full", "?size=full&path=other"):
        async with client.get(endpoint + query) as response:
            assert response.status == 400
            assert response.headers["Cache-Control"] == "no-store"


async def test_only_registered_images_even_with_warm_cache(images):
    store, client, base, _ = images
    ref = await store.put(CID, picture(), "image/png", "fake-tool")
    async with client.get(url(base, ref.asset_id) + "?size=thumb") as response:
        assert response.status == 200
    for endpoint in (
        url(base, ref.asset_id, OTHER),
        url(base, ref.asset_id, "unknown"),
        url(base, "0" * 64),
        url(base, "unknown"),
    ):
        async with client.get(endpoint + "?size=thumb") as response:
            assert response.status == 404
            assert response.headers["Cache-Control"] == "no-store"
            assert (await response.json())["error"]["code"] == "not_found"
    original = store.resolve(store.snapshot(), CID, ref.asset_id).path
    original.chmod(0o600)
    original.write_bytes(b"broken")
    async with client.get(url(base, ref.asset_id) + "?size=thumb") as response:
        assert response.status == 404


async def test_non_image_and_mismatched_types(images):
    store, client, base, _ = images
    for data, mime in (
        (b"private", "text/plain"),
        (b"<svg/>", "image/svg+xml"),
        (b"not a picture", "image/png"),
        (picture(), "image/jpeg"),
    ):
        ref = await store.put(CID, data, mime, "fake-tool")
        for size in ("full", "thumb"):
            async with client.get(url(base, ref.asset_id) + "?size=" + size) as response:
                assert response.status == 415
                assert response.headers["Cache-Control"] == "no-store"
                assert response.content_type == "application/json"
                assert "shared/assets" not in await response.text()


async def test_explicit_sharing_grants_image_access(images):
    store, client, base, _ = images
    data = picture()
    ref = await store.put(CID, data, "image/png", "fake-tool")
    store.share(CID, ref.asset_id, [OTHER])
    async with client.get(url(base, ref.asset_id, OTHER) + "?size=full") as response:
        assert response.status == 200
        assert await response.read() == data


async def test_restricted_asset_matches_missing_and_does_not_create_cache(images, tmp_path):
    store, client, base, _ = images
    await store.put(CID, picture(), "image/png", "inbound", inbound_only=True)
    appearance = AppearanceFiles(tmp_path, CID, store.clock)
    content = base64.b64encode(picture(color="blue")).decode("ascii")
    appearance.change("add", {"content": content, "label": "示例"})
    inbound, reference = store.snapshot().registrations
    assert inbound.inbound_only and reference.appearance_only
    async with client.get(url(base, "0" * 64) + "?size=full") as missing:
        assert missing.status == 404
        expected = await missing.read()
    for ref in (inbound, reference):
        for size in ("full", "thumb"):
            async with client.get(url(base, ref.asset_id) + "?size=" + size) as response:
                assert response.status == 404
                assert await response.read() == expected
                assert response.headers["Cache-Control"] == "no-store"
    assert not (tmp_path / "run/webui-thumbs").exists()


async def test_cache_reuses_and_evicts_oldest_entries_only(images, tmp_path, monkeypatch):
    store, client, base, _ = images
    cache = tmp_path / "run/webui-thumbs"
    cache.mkdir()
    unrelated = cache / "leave-alone.txt"
    unrelated.write_bytes(b"unrelated")
    paths = []
    for index, color in enumerate(("red", "blue", "green")):
        ref = await store.put(CID, picture(color=color), "image/png", "fake-tool")
        endpoint = url(base, ref.asset_id) + "?size=thumb"
        async with client.get(endpoint) as response:
            assert response.status == 200
            expected = await response.read()
        (path,) = set(cache.iterdir()) - {unrelated, *paths}
        paths.append(path)
        os.utime(path, (100 + index, 100 + index))
        timestamp = path.stat().st_mtime_ns
        async with client.get(endpoint) as response:
            assert await response.read() == expected
            assert path.stat().st_mtime_ns == timestamp

    assert webui_assets.CACHE_BYTES == 200 * 1024 * 1024
    cap = sum(path.stat().st_size for path in paths[1:]) + 200
    monkeypatch.setattr(webui_assets, "CACHE_BYTES", cap)
    ref = await store.put(CID, picture(size=(1, 1)), "image/png", "fake-tool")
    async with client.get(url(base, ref.asset_id) + "?size=thumb") as response:
        assert response.status == 200
    assert not paths[0].exists()
    assert all(path.exists() for path in paths[1:])
    assert sum(p.stat().st_size for p in cache.iterdir() if p != unrelated) <= cap
    assert unrelated.read_bytes() == b"unrelated"


async def test_cache_concurrent_read_and_recovery(images, tmp_path):
    store, client, base, _ = images
    ref = await store.put(CID, picture(size=(100, 80)), "image/png", "fake-tool")
    endpoint = url(base, ref.asset_id) + "?size=thumb"

    async def get_thumb():
        async with client.get(endpoint) as response:
            assert response.status == 200
            return await response.read()

    results = await asyncio.gather(*(get_thumb() for _ in range(4)))
    assert len(set(results)) == 1
    with Image.open(BytesIO(results[0])) as image:
        assert image.size == (100, 80)
    (path,) = (tmp_path / "run/webui-thumbs").iterdir()
    path.write_bytes(b"corrupt")
    assert await get_thumb() == results[0]
    assert path.read_bytes() != b"corrupt"
    other = tmp_path / "unrelated"
    os.link(path, other)
    assert await get_thumb() == results[0]
    assert path.samefile(other)
