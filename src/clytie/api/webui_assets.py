"""Serve verified local asset bytes. A thumbnail never grants access to an asset."""

import asyncio
import hashlib
import re
import stat
import threading
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps

from clytie.assets import AssetError, AssetStore
from clytie.plugin_host.snapshots import SnapshotError, atomic_write, contained

from .auth import APIError

ROUTE = "/companions/<cid>/assets/<asset_id>"
FORMATS = {f"image/{fmt.lower()}": fmt for fmt in ("PNG", "JPEG", "WEBP", "GIF")}
THUMB_EDGE = 640
# Each generated PNG contains only RGBA pixels, with room for encoding overhead.
_MAX_THUMB_BYTES = THUMB_EDGE**2 * 5
CACHE_BYTES = 200 * 1024 * 1024
_cache_lock = threading.Lock()
_decoders = threading.BoundedSemaphore(2)


@dataclass(frozen=True)
class ImageResponse:
    body: bytes
    media_type: str


async def read_image(home, clock, cid, asset_id, query):
    if set(query) != {"size"} or query["size"] not in ("thumb", "full"):
        raise APIError("invalid_request")
    return await asyncio.to_thread(_read, home, clock, cid, asset_id, query["size"])


def _read(home, clock, cid, asset_id, size):
    try:
        store = AssetStore(home, clock)
        resolved = store.resolve(store.snapshot(), cid, asset_id)
        row = resolved.registration
        if row.restricted:
            raise APIError("not_found", 404)
        fmt = FORMATS.get(row.media_type)
        if not fmt:
            raise APIError("unsupported_media_type", 415)
        data = store.read_resolved(resolved)
    except (AssetError, KeyError, OSError):
        raise APIError("not_found", 404) from None

    try:
        with _decoders, Image.open(BytesIO(data), formats=[fmt]) as image:
            if image.format != fmt:
                raise APIError("unsupported_media_type", 415)
            if size == "full":
                image.load()
                return ImageResponse(data, row.media_type)
            return ImageResponse(_thumbnail(store.home, asset_id, image), "image/png")
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        raise APIError("unsupported_media_type", 415) from None


def _thumbnail(home, asset_id, image):
    path = home / "run/webui-thumbs" / (asset_id + ".thumb")
    try:
        with _cache_lock:
            if _cache_file(home, path):
                with path.open("rb") as source:
                    checksum = source.read(32)
                    body = source.read(_MAX_THUMB_BYTES)
                if checksum == _checksum(asset_id, body):
                    return body
    except (OSError, SnapshotError):
        pass

    image.thumbnail((THUMB_EDGE, THUMB_EDGE), Image.Resampling.LANCZOS)
    ImageOps.exif_transpose(image, in_place=True)
    with image.convert("RGBA") as frame, BytesIO() as output:
        frame.info.clear()
        frame.save(output, "PNG")
        body = output.getvalue()
    try:
        with _cache_lock:
            _cache_file(home, path)
            atomic_write(path, _checksum(asset_id, body) + body)
            _trim(home, path.parent)
    except (OSError, SnapshotError):
        pass  # The cache is optional, including on a read-only filesystem.
    return body


def _cache_file(home, path):
    contained(home, path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SnapshotError("unsafe thumbnail path")
    return True


def _checksum(asset_id, body):
    # A damaged entry or a thumbnail copied from a different asset is a miss.
    return hashlib.sha256(asset_id.encode("ascii") + body).digest()


def _trim(home, directory):
    entries = []
    for path in directory.iterdir():
        if not re.fullmatch(r"[0-9a-f]{64}\.thumb", path.name):
            continue
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            entries.append((info.st_mtime_ns, path, info.st_size))
    total = sum(size for _, _, size in entries)
    if total <= CACHE_BYTES:
        return
    for _, path, size in sorted(entries):
        if _cache_file(home, path):
            path.unlink()
            total -= size
            if total <= CACHE_BYTES:
                break
