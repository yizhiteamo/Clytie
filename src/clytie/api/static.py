"""Public, data-free UI assets. Only the application package is addressable."""

import re
from pathlib import Path

from aiohttp import web

from .auth import APIError

ROOT = Path(__file__).parent.parent / "webui"
TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
IMAGE_HEADERS = {
    "Content-Disposition": "inline",
    "Cache-Control": f"private, max-age={24 * 60 * 60}",
    "Vary": "Cookie, Authorization",
}


async def secure_response(request, response):
    response.headers.update(HEADERS)
    response.headers.setdefault("Cache-Control", "no-store")


def asset(path):
    name = "index.html" if path == "/" else path.removeprefix("/ui/")
    # Flat asset directory. Reject drive names, streams and all path separators.
    if ".." in name or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", name):
        raise APIError("not_found", 404)
    file = ROOT / name
    mime = TYPES.get(file.suffix)
    try:
        if not mime or ROOT.is_symlink() or file.is_symlink() or not file.is_file():
            raise APIError("not_found", 404)
        return web.Response(body=file.read_bytes(), content_type=mime)
    except (OSError, ValueError):
        raise APIError("not_found", 404) from None
