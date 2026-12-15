"""Only loopback servers and synthetic DNS answers."""

import asyncio
import base64
import socket
from urllib.parse import urlsplit

import pytest

from clytie.plugin_host import public_proxy as proxy
from clytie.plugin_host.manifests import ManifestError, read_manifest
from clytie.sdk import CancelToken, FetchedVideo, LinkVideoInfo, VideoFetcher
from clytie.sdk.testing import FakeContext

from .host_helpers import ROOT, enable, host, plugin

CID = "companion_a"
PID = "fictional-fetch"
SOURCE = """
from clytie.sdk import FetchedVideo, LinkVideoInfo

class Plugin:
    async def start(self,ctx):
        self.ctx=ctx
    async def stop(self):
        pass
    def factory(self):
        return self
    async def inspect(self,url,*,cancel):
        return LinkVideoInfo(url=url)
    async def fetch(self,url,*,directory,max_seconds,max_bytes,cancel):
        return FetchedVideo(name="sample",media_type="video/mp4",size_bytes=6)
"""
CONTRIBUTION = {"video_fetcher": {"factory": "factory"}}


@pytest.mark.parametrize("permissions", [[], ["network"], ["network", "network.public"]])
def test_fetcher_requires_public_only(tmp_path, permissions):
    path = plugin(tmp_path, PID, SOURCE, contributes=CONTRIBUTION, permissions=permissions)
    with pytest.raises(ManifestError):
        read_manifest(path, repo_root=ROOT)


@pytest.mark.parametrize(
    "permissions", [["network.public"], ["subprocess"], ["subprocess", "network.public"]]
)
async def test_proxy_permissions_and_fetcher_lifecycle(tmp_path, permissions):
    public = "network.public" in permissions
    plugin(
        tmp_path, PID, SOURCE, contributes=CONTRIBUTION if public else {}, permissions=permissions
    )
    h = host(tmp_path, backends=lambda *_: {"subprocess": object()})
    try:
        runtime = await enable(h, PID)
        ctx = runtime.ctx
        assert hasattr(ctx, "public_proxy") == (len(permissions) == 2)
        assert hasattr(
            FakeContext(PID, root=tmp_path, permissions=permissions), "public_proxy"
        ) == hasattr(ctx, "public_proxy")
        if public:
            assert isinstance(runtime.plugin, VideoFetcher)
            args = (
                CID,
                PID,
                "video_fetcher",
                "video_fetcher",
                "https://example.invalid",
                CancelToken(),
            )
            assert isinstance(await h.invoke(*args, method="inspect"), LinkVideoInfo)
            assert isinstance(await h.invoke(*args, tmp_path, 10, 20, method="fetch"), FetchedVideo)
        if len(permissions) == 2:
            endpoint = urlsplit(ctx.public_proxy.url())
            assert endpoint.username and endpoint.password
            assert await query(endpoint, b"CONNECT example.invalid:443", auth=False) == 407
    finally:
        await h.close()
    if len(permissions) == 2:
        with pytest.raises(OSError):
            await asyncio.open_connection(endpoint.hostname, endpoint.port)


async def send(endpoint, line, auth=True):
    reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
    token = base64.b64encode(f"{endpoint.username}:{endpoint.password}".encode())
    auth_value = b"Basic " + token
    writer.write(
        line
        + b" HTTP/1.1\r\n"
        + (b": ".join((b"Proxy-Authorization", auth_value)) + b"\r\n" if auth else b"")
        + b"\r\n"
    )
    await writer.drain()
    return reader, writer


async def query(endpoint, line, auth=True):
    reader, writer = await send(endpoint, line, auth)
    try:
        return int((await reader.readline()).split()[1])
    finally:
        writer.close()


@pytest.fixture
async def service():
    warnings = []

    class Log:
        def warning(self, *args, **kw):
            warnings.append((args, kw))

    server = proxy.PublicProxy(Log())
    try:
        yield urlsplit(server.url()), warnings
    finally:
        await server.close()


def fake_resolver(monkeypatch, addresses):
    async def resolve(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port)) for ip in addresses]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.1.1",
        "169.254.1.1",
        "100.64.1.1",
        "224.0.0.1",
        "240.0.0.1",
        "0.0.0.0",
        "::",
        "::1",
        "fc00::1",
        "fe80::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "64:ff9b::a00:1",
        "2002:7f00:1::",
    ],
)
async def test_proxy_rejects_nonpublic_and_mixed_answers(monkeypatch, service, address):
    endpoint, warnings = service
    fake_resolver(monkeypatch, ["8.8.8.8", address])

    async def denied(*args, **kw):
        pytest.fail("rejected address reached dial")

    monkeypatch.setattr(proxy, "dial", denied)
    assert await query(endpoint, b"CONNECT example.invalid:443") == 403
    assert warnings and address not in str(warnings) and "example.invalid" not in str(warnings)


@pytest.mark.parametrize(
    "line",
    [
        *(f"CONNECT example.invalid:{p}".encode() for p in (0, 8, 22, 25, 1023, 2**16)),
        *(f"GET http://example.invalid:{p}/".encode() for p in (8, 22, 25, 1023, 2**16)),
        b"CONNECT example.invalid:80",
        b"CONNECT example.invalid:81",
        b"GET http://example.invalid:443/test",
        b"GET http://example.invalid:0/",
    ],
)
async def test_proxy_rejects_wrong_ports(service, line, monkeypatch):
    async def denied(*args, **kwargs):
        pytest.fail("invalid port reached resolver")

    monkeypatch.setattr(proxy, "connect_public", denied)
    assert await query(service[0], line) == 403


@pytest.mark.parametrize("port", [None, 1024, 4483, 8082, 2**16 - 1])
async def test_proxy_pins_checked_ip_and_contains_credentials(service, monkeypatch, port):
    endpoint, _ = service
    addresses = ["8.8.8.8"]
    fake_resolver(monkeypatch, addresses)
    seen = []

    async def handler(reader, writer):
        line = await reader.readline()
        if line.startswith(b"GET"):
            seen.append(line + await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        else:
            writer.write(line)
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as local:
        calls = []

        async def dial(ip, port, **kw):
            calls.append((ip, port, kw["flags"]))
            return await asyncio.open_connection("127.0.0.1", local.sockets[0].getsockname()[1])

        monkeypatch.setattr(proxy, "dial", dial)
        host = f"example.invalid:{port}" if port else "example.invalid"
        get = f"GET http://{host}/a?k=v".encode()
        connect = f"CONNECT example.invalid:{port or 443}".encode()
        assert await query(endpoint, get) == 200
        assert seen == [
            f"GET /a?k=v HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
        ]
        reader, writer = await send(endpoint, connect)
        assert b"200" in await reader.readuntil(b"\r\n\r\n")
        writer.write(b"opaque\n")
        assert await reader.readline() == b"opaque\n"
        writer.close()
        addresses.append("::1")
        assert await query(endpoint, connect) == 403
        assert await query(endpoint, get) == 403
        assert calls == [
            ("8.8.8.8", port or 80, socket.AI_NUMERICHOST),
            ("8.8.8.8", port or 443, socket.AI_NUMERICHOST),
        ]


async def test_proxy_connection_limit_and_idle(monkeypatch, service):
    endpoint, _ = service
    # Hold all slots with incomplete headers, then exercise the real idle timer at a short interval.
    assert proxy.MAX_CONNECTIONS == 16 and proxy.IDLE_SECONDS == 60
    connections = [
        await asyncio.open_connection(endpoint.hostname, endpoint.port) for _ in range(16)
    ]
    try:
        reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
        assert b"503" in await reader.readline()
        writer.close()
    finally:
        for _, writer in connections:
            writer.close()
    monkeypatch.setattr(proxy, "IDLE_SECONDS", 0.05)
    other = proxy.PublicProxy(None)
    try:
        target = urlsplit(other.url())
        assert target.password != endpoint.password
        reader, writer = await asyncio.open_connection(target.hostname, target.port)
        assert await reader.read(1) == b""
        writer.close()
    finally:
        await other.close()
