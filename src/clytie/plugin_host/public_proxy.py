"""Per-plugin loopback HTTP proxy. Resolve once per connection and dial only a checked IP."""

import asyncio
import base64
import re
import secrets
import socket
from asyncio import open_connection as dial
from urllib.parse import urlsplit

from .http import _is_public

CHUNK_BYTES = 64 * 1024
MAX_CONNECTIONS = 16
IDLE_SECONDS = 60


async def connect_public(host, port):
    addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or not all(_is_public(addr[4][0]) for addr in addresses):
        raise ValueError("address")
    for family, _, _, _, sockaddr in addresses:
        try:
            return await dial(sockaddr[0], port, family=family, flags=socket.AI_NUMERICHOST)
        except OSError:
            continue
    raise OSError("connect")


def parse_headers(data):
    first, *lines = data[:-4].split(b"\r\n")
    method, target, version = first.decode("ascii").split(" ")
    if version not in {"HTTP/1.0", "HTTP/1.1"}:
        raise ValueError("version")
    headers = {}
    for line in lines:
        key, sep, value = line.partition(b":")
        key = key.lower()
        if (
            not sep
            or not re.fullmatch(rb"[a-z0-9_-]+", key)
            or key in headers
            or b"\r" in value
            or b"\n" in value
            or b"\0" in value
        ):
            raise ValueError("header")
        headers[key] = value.strip()
    return method, target, headers


def destination(method, target, headers):
    tunnel = method == "CONNECT"
    if not re.fullmatch(r"[\x21-\x7e]+", target) or "\\" in target:
        raise ValueError("target")
    url = urlsplit("//" + target if tunnel else target)
    if not url.hostname or url.username is not None or url.fragment or "%" in url.netloc:
        raise ValueError("host")
    port = url.port
    if tunnel:
        if port is None or (port != 443 and port < 1024) or url.path or url.query:
            raise ValueError("port")
        return url.hostname, port, None, 0
    if port is None:
        port = 80
    if port != 80 and port < 1024:
        raise ValueError("port")
    if method not in {"GET", "HEAD", "POST"} or url.scheme != "http":
        raise ValueError("protocol")
    length = headers.get(b"content-length", b"0")
    if not length.isdigit() or b"transfer-encoding" in headers or b"upgrade" in headers:
        raise ValueError("framing")
    path = (url.path or "/") + ("?" + url.query if url.query else "")
    request = [f"{method} {path} HTTP/1.1".encode(), f"Host: {url.netloc}".encode()]
    for key, value in headers.items():
        if key not in {
            b"host",
            b"connection",
            b"keep-alive",
            b"cookie",
            b"authorization",
        } and not key.startswith(b"proxy-"):
            request.append(key + b": " + value)
    return url.hostname, port, b"\r\n".join([*request, b"Connection: close", b"", b""]), int(length)


class PublicProxy:
    def __init__(self, log):
        self.log = log
        self._server = None
        self._clients = set()
        self._closed = False

    def url(self):
        if self._closed:
            raise RuntimeError("proxy closed")
        if self._server is None:
            auth = secrets.token_hex(12) + ":" + secrets.token_hex(24)
            self._auth = b"Basic " + base64.b64encode(auth.encode())
            # url() is synchronous. Listen before handing the address to the child.
            sock = socket.socket()
            try:
                sock.bind(("127.0.0.1", 0))
                sock.listen(MAX_CONNECTIONS)
                sock.setblocking(False)
                self._url = f"http://{auth}@127.0.0.1:{sock.getsockname()[1]}"
                self._server = asyncio.create_task(asyncio.start_server(self._accept, sock=sock))
            except BaseException:
                sock.close()
                raise
        return self._url

    async def close(self):
        self._closed = True
        if self._server:
            server = await self._server
            server.close()
            for task in self._clients:
                task.cancel()
            await asyncio.gather(*self._clients, return_exceptions=True)
            await server.wait_closed()

    def _refuse(self, writer, status, reason):
        self.log.warning("public_proxy.rejected", count=1, reason=reason)
        auth = b'Proxy-Authenticate: Basic realm="proxy"\r\n' if status == 407 else b""
        writer.write(
            f"HTTP/1.1 {status} Refused\r\n".encode()
            + auth
            + b"Connection: close\r\nContent-Length: 0\r\n\r\n"
        )

    def _accept(self, reader, writer):
        if self._closed or len(self._clients) >= MAX_CONNECTIONS:
            self._refuse(writer, 503, "capacity")
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)
        task.add_done_callback(lambda _: writer.close())

    async def _handle(self, reader, writer):
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        timer = loop.call_later(IDLE_SECONDS, task.cancel)
        remote = None
        pipes = []

        async def relay(src, dst, remaining=None):
            nonlocal timer
            while remaining is None or remaining > 0:
                chunk = await src.read(
                    CHUNK_BYTES if remaining is None else min(CHUNK_BYTES, remaining)
                )
                if not chunk:
                    return
                timer.cancel()
                timer = loop.call_later(IDLE_SECONDS, task.cancel)
                dst.write(chunk)
                await dst.drain()
                if remaining is not None:
                    remaining -= len(chunk)

        try:
            method, target, headers = parse_headers(await reader.readuntil(b"\r\n\r\n"))
            if not secrets.compare_digest(headers.get(b"proxy-authorization", b""), self._auth):
                self._refuse(writer, 407, "auth")
                return
            host, port, request, size = destination(method, target, headers)
            upstream, remote = await connect_public(host, port)
            if request is None:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                pipes = [
                    asyncio.create_task(relay(reader, remote)),
                    asyncio.create_task(relay(upstream, writer)),
                ]
                await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
            else:
                remote.write(request)
                await remote.drain()
                await relay(reader, remote, size)
                await relay(upstream, writer)
        except (ValueError, asyncio.LimitOverrunError):
            self._refuse(writer, 403, "target")
        except (OSError, asyncio.IncompleteReadError):
            if not remote:
                self._refuse(writer, 502, "connection")
        finally:
            timer.cancel()
            for pipe in pipes:
                pipe.cancel()
            if remote:
                remote.close()
            await asyncio.gather(*pipes, return_exceptions=True)
