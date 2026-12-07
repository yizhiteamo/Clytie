"""沿用伴侣管道反向请求守护进程。双方的收包循环均不等待请求完成。"""

import asyncio
import json
from uuid import uuid4


def fits_frame(data):
    # Lines 的普通帧上限为 1 MiB，保留外层字段的空间。
    return len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode()) < 1024 * 1024 - 1024


class SettingsChannel:
    def __init__(self, emit):
        self.emit = emit
        self.pending = {}
        self.closed = False

    async def request(self, args, *, owner, private):
        if self.closed or not fits_frame(args):
            return {"error": "unavailable"}
        key = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            self.emit("settings_request", id=key, args=args, owner=owner, private=private)
            return await future
        except OSError:
            return {"error": "unavailable"}
        finally:
            self.pending.pop(key, None)

    def receive(self, msg):
        future = self.pending.get(msg.get("id"))
        if future and not future.done():
            future.set_result(msg["result"])

    def close(self):
        self.closed = True
        for future in self.pending.values():
            if not future.done():
                future.set_result({"error": "unavailable"})


async def respond(svc, cid, child, msg):
    result = {"error": "unavailable"}
    try:
        if svc.adjust_setting and svc.children.get(cid) is child and not svc.stopping:
            reply = await svc.adjust_setting(
                cid,
                msg["args"],
                owner=msg["owner"] is True,
                private=msg["private"] is True,
                child=child,
            )
            if fits_frame(reply):
                result = reply
    except Exception:
        # The request may contain a private reason. Never log exceptions or the frame.
        svc.log.warning("supervisor.settings_request_failed")
    if svc.children.get(cid) is child:
        try:
            await svc.command(child, "settings_reply", id=msg["id"], result=result)
        except (OSError, ValueError):
            pass
