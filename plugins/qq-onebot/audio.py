"""OneBot 语音引用和 get_record 回包。只在内存中解码。"""

import asyncio
import base64
import binascii
import json

from clytie.sdk import MediaTooLarge, WebSocketClosed
from clytie.sdk.types import MediaContent


def record_file(raw):
    if not raw or len(raw) > 4096:
        raise ValueError("unsupported")
    try:
        reference = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("unsupported") from None
    file = reference.get("file") if isinstance(reference, dict) else None
    if not isinstance(file, str) or not file.strip() or "://" in file:
        raise ValueError("unsupported")
    return file


def _mp3_header(data):
    offset = 0
    if data.startswith(b"ID3"):
        if (
            len(data) < 10
            or data[3] not in (2, 3, 4)
            or data[4] == 255
            or any(n & 0x80 for n in data[6:10])
        ):
            return False
        for value in data[6:10]:
            offset = (offset << 7) | value
        offset += 10
        if data[3] == 4 and data[5] & 0x10:
            offset += 10
    header = data[offset : offset + 4]
    return (
        len(header) == 4
        and header[0] == 0xFF
        and header[1] & 0xE6 == 0xE2
        and header[1] & 0x18 != 0x08
        and header[2] >> 4 != 15
        and header[2] & 0x0C != 0x0C
        and header[3] & 3 != 2
    )


def decoded_content(result, max_bytes):
    if not isinstance(result, dict) or result.get("status") != "ok":
        raise ValueError("failed")
    fields = result.get("data")
    encoded = fields.get("base64") if isinstance(fields, dict) else None
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("failed")
    if len(encoded) > 4 * ((max_bytes + 2) // 3):
        raise MediaTooLarge()
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("failed") from None
    if len(data) > max_bytes:
        raise MediaTooLarge()
    return data


def record_content(result, max_bytes):
    data = decoded_content(result, max_bytes)
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        media_type = "audio/wav"
    elif data.startswith(b"OggS"):
        media_type = "audio/ogg"
    elif _mp3_header(data):
        media_type = "audio/mpeg"
    else:
        raise ValueError("failed")
    return MediaContent(data=data, media_type=media_type)


async def _action(ws, action, params, cancel):
    # 每条短连接只核号、取一次媒体。事件和其他回包不进入主连接的分发流程。
    await ws.send_text(json.dumps({"action": action, "params": params, "echo": action}))
    while True:
        raw = await ws.receive(cancel)
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and "post_type" not in value and value.get("echo") == action:
            return value


class RecordFetcher:
    def __init__(self, ctx):
        self.ctx = ctx
        self._slots = asyncio.Semaphore(2)
        self._active = set()

    async def video(self, file, max_bytes, cancel):
        job = asyncio.create_task(self._exchange(file, max_bytes, cancel, video=True))
        self._active.add(job)
        try:
            return await job
        finally:
            self._active.discard(job)

    async def _exchange(self, file, max_bytes, cancel, *, video=False):
        async with self._slots:
            credential_value = await self.ctx.credentials.account_secret()
            expected = self.ctx.identity.self_account()
            if not credential_value or expected is None:
                raise ValueError("failed")
            headers = {}
            headers["Authorization"] = "Bearer " + credential_value
            ws = await self.ctx.websocket.connect(
                self.ctx.config["url"],
                headers=headers,
                timeout_s=min(self.ctx.config.get("connect_timeout_s", 10), 10),
                max_message_bytes=4 * ((max_bytes + 2) // 3) + (1024**2 if video else 8192),
            )
            try:
                login = await _action(ws, "get_login_info", {}, cancel)
                identity = login.get("data")
                if (
                    login.get("status") != "ok"
                    or not isinstance(identity, dict)
                    or str(identity.get("user_id")) != expected
                ):
                    raise ValueError("failed")
                if video:
                    result = await _action(ws, "get_file", {"file_id": file}, cancel)
                    fields = result.get("data")
                    if result.get("status") != "ok" or not isinstance(fields, dict):
                        raise ValueError("failed")
                    if fields.get("base64"):
                        data = await asyncio.to_thread(decoded_content, result, max_bytes)
                        return MediaContent(data=data, media_type="application/octet-stream")
                    return fields.get("url")
                result = await _action(
                    ws, "get_record", {"file": file, "out_format": "mp3"}, cancel
                )
                return record_content(result, max_bytes)
            except WebSocketClosed as exc:
                if exc.close_code == 1009:
                    raise MediaTooLarge() from None
                raise ValueError("failed") from None
            finally:
                await ws.close()

    async def fetch(self, raw, cancel, max_bytes):
        file = record_file(raw)
        job = asyncio.create_task(self._exchange(file, max_bytes, cancel))
        self._active.add(job)
        timer = asyncio.create_task(self.ctx.clock.sleep(10))
        cancelled = asyncio.create_task(cancel.wait())
        status, size = "failed", 0
        try:
            done, _ = await asyncio.wait(
                (job, timer, cancelled), return_when=asyncio.FIRST_COMPLETED
            )
            cancel.raise_if_cancelled()
            if job not in done:
                raise ValueError("failed")
            result = await job
            status, size = "ok", len(result.data)
            return result
        except MediaTooLarge:
            status = "too_large"
            raise
        except Exception:
            raise ValueError("failed") from None
        finally:
            for task in (job, timer, cancelled):
                task.cancel()
            await asyncio.gather(job, timer, cancelled, return_exceptions=True)
            self._active.discard(job)
            self.ctx.log.info("qq.action", action="get_record", status=status, bytes=size)

    async def close(self):
        jobs = tuple(self._active)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
