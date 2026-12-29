"""Numbered inbound video segments and a single, cancellable viewing slot per companion."""

import asyncio
import os
import re
import stat
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from clytie.plugin_host.material_images import tool_deadline
from clytie.plugin_host.snapshots import contained, identifier
from clytie.sdk import MediaTooLarge, PluginUnavailable
from clytie.sdk.types import Denial, Invocation, Material, Plan, ToolResult, ToolSpec, VideoFile

from . import link_video

WATCH = ToolSpec(
    name="core_watch_video",
    description="按视频编号或链接观看。别人发来视频网站链接、分享视频卡片或网页资料提示有视频时，按下面的规则判断。读网页只能看到封面和文字，想知道视频内容时要看视频，不要根据封面猜。对方让你看、问视频里的内容，或者你要评价、回应这段视频时看。问到看过的视频，先用已有资料。没看过的视频不描述内容，也不假装看过。",
    when_not_to_use="只是顺手分享、和你没关系的群视频、刷屏的视频和已经聊过去的旧视频不看。",
    parameters={
        "type": "object",
        "properties": {
            "number": {
                "type": "integer",
                "minimum": 1,
                "description": "视频编号。和 url 只给一个。",
            },
            "url": {
                "type": "string",
                "description": "这次上下文中出现的完整 http 或 https 链接，最多 2000 字符。和 number 只给一个。",
            },
            "question": {"type": "string", "maxLength": 200},
        },
        "additionalProperties": False,
    },
)
MESSAGES = {
    "link_rejected": "只能看这次聊天里出现过的链接",
    "no_video": "这个链接里没找到能看的视频",
    "needs_login": "这个视频要登录才能看，我看不了",
    "live": "直播看不了",
    "restricted": "这个视频有地区限制，看不了",
    "fetcher_unavailable": "现在看不了链接里的视频",
    "daily_limit": "今天看不了了",
    "unsupported": "这个视频打不开",
    "fetch_failed": "视频取不到了，可能已经过期",
    "too_large": "视频太大，看不了",
    "unreadable": "视频打不开",
    "reader_unavailable": "现在看不了视频",
    "model_error": "刚才没看成",
    "timeout": "视频太长，没看完",
    "cancelled": "",
}


def watch_audit_schema():
    schema = WATCH.model_dump(mode="json")["parameters"]
    schema["properties"]["url"]["x-clytie-sensitive"] = True
    return schema


def duration(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}分{seconds}秒" if minutes else f"{seconds}秒"


def minutes(seconds):
    return f"{seconds / 60:.2f}".rstrip("0").rstrip(".")


def source(key, index):
    # Internal material identifier. Neither a platform file reference nor a download URL.
    return uuid5(NAMESPACE_URL, f"clytie:video:{key}:{index}").urn


def video_label(part, number):
    length = "" if part.duration_s is None else "：" + duration(part.duration_s)
    return f"[视频 #{number}{length}，可用 core_watch_video 观看]"


def number_videos(text, offsets, videos, numbers):
    if numbers is None or not videos:
        return text, offsets
    chunks = []
    start = shift = 0
    adjusted = []
    pending = iter(offsets)
    current = next(pending, None)
    for pos, key, slot in videos:
        part, sender = slot
        while current and current[0] < pos:
            adjusted.append((current[0] + shift, current[1]))
            current = next(pending, None)
        number, _, _ = numbers.setdefault(key, (len(numbers) + 1, part, sender))
        label = video_label(part, number)
        chunks.extend((text[start:pos], label))
        shift += len(label) - len("[视频]")
        start = pos + len("[视频]")
    if current:
        adjusted.append((current[0] + shift, current[1]))
        adjusted.extend((pos + shift, slot) for pos, slot in pending)
    return "".join(chunks) + text[start:], adjusted


def _remove(path):
    if os.name == "nt" and path.exists():
        path.chmod(stat.S_IWRITE)
    path.unlink(missing_ok=True)


def _write(path, data):
    with path.open("xb") as f:
        f.write(data)
    path.chmod(stat.S_IREAD)


class VideoService:
    def __init__(self, agent):
        self.agent = agent
        self.lock = asyncio.Lock()
        self.config = agent.config.get("video", {})
        self.reader = self.config.get("reader")
        self.fetcher = self.config.get("fetcher")
        self.cleanup_warnings = set()
        home = agent.host.home
        self.folder = contained(home, home / "run" / "tmp" / "video" / identifier(agent.cid))
        if self.folder.is_dir():
            for path in self.folder.iterdir():
                if re.fullmatch(r"[a-f0-9]{32}\.video", path.name):
                    _remove(contained(self.folder, path))

                elif re.fullmatch(r"[a-f0-9]{32}\.download", path.name):
                    self.cleanup(path)

    def cleanup(self, path):
        if not link_video.clean(path):
            self.agent.log.warning("video.cleanup_pending")
            self.cleanup_warnings.add(
                "video_cleanup:" + str(path.relative_to(self.agent.host.home))
            )

    def enabled(self):
        return bool(
            self.reader
            and self.agent.features.supports_tools
            and self.agent.host.allows_video(self.agent.cid, self.reader)
        )

    def links_enabled(self):
        return bool(self.fetcher and self.agent.host.is_active(self.agent.cid, self.fetcher))

    def available(self, actor, conversation, *, link=False):
        agent = self.agent
        if not (
            self.enabled()
            and actor
            and agent.scope_allows(actor, WATCH.name, conversation)
            and (actor.role == "owner" or not agent.protection.active)
        ):
            return False
        if link:
            return self.links_enabled()
        channel = agent.kernel.delivery.channels.get(conversation.channel_id)
        return bool(channel and channel.features().supports_video_fetch)

    def remaining(self):
        agent = self.agent
        clock = agent.clock
        midnight = (
            clock.now()
            .astimezone(clock.local_tz)
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )
        count, used = agent.ledger.db.execute(
            """SELECT count(*),coalesce(sum(json_extract(data,'$.watched_s')),0)
            FROM audit WHERE json_extract(data,'$.kind')='video.watch'
            AND json_extract(data,'$.status') in ('ok','partial')
            AND julianday(json_extract(data,'$.at'))>=julianday(?)""",
            (midnight.isoformat(),),
        ).fetchone()
        if count >= self.config.get("daily_count", 100):
            return 0
        return self.config.get("daily_minutes", 120) * 60 - used

    async def run(self, trace, conversation, actor, call, images, on_accepted):
        link = "url" in call.arguments

        # Some model APIs reject top-level schema combinators on every request.
        if link == ("number" in call.arguments):
            return ToolResult(
                call_id=call.call_id,
                status="error",
                data={},
                content="invalid_arguments",
                error={"code": "invalid_arguments", "message": ""},
            )

        def recheck():
            if not self.available(actor, conversation, link=link):
                return Denial(reason_code="permission", message_for_model="现在不能看视频")

        if denial := recheck():
            return ToolResult(
                call_id=call.call_id, status="denied", data={}, content=denial.message_for_model
            )
        if link:
            url = link_video.normalize(call.arguments["url"])
            viewing = Viewing(self, call, None, None, None)
            viewing.url = url if url and images and url in (images.video_links or ()) else None
        else:
            videos = images.videos if images else None
            number = call.arguments["number"]
            choice = next(
                (
                    (key, part, sender)
                    for key, (n, part, sender) in (videos or {}).items()
                    if n == number
                ),
                None,
            )
            if not choice:
                return ToolResult(
                    call_id=call.call_id, status="error", data={}, content="视频编号无效"
                )
            viewing = Viewing(self, call, *choice)
        inv = Invocation(
            companion_id=self.agent.cid, actor=actor, conversation=conversation, trace_id=trace
        )
        result = await self.agent.kernel.execute(
            trace,
            "core",
            call,
            viewing,
            inv,
            recheck=recheck,
            on_accepted=on_accepted,
            schema=watch_audit_schema(),
        )
        if isinstance(result, Denial):
            return ToolResult(
                call_id=call.call_id, status="denied", data={}, content=result.message_for_model
            )
        if isinstance(result, dict):
            if result.get("result"):
                return ToolResult.model_validate(result["result"]).model_copy(
                    update={"call_id": call.call_id}
                )
            return ToolResult(call_id=call.call_id, status="ok", data={}, content="已经在看了")
        return result


class Viewing:
    def __init__(self, service, call, key, part, sender):
        self.sender = sender
        self.service = service
        self.agent = service.agent
        self.call, self.key, self.part = call, key, part
        self.info = self.reading = None
        self.link = "url" in call.arguments
        self.url = self.link_info = None
        self.fetch_s = self.fetched_bytes = 0
        self.download_created = False
        self.owned = False

    def idempotency_key(self, call, invocation):
        return call.call_id

    async def prepare(self, call, invocation):
        return Plan(heavy=True, summary="看视频", data={})

    def _audit(self, **fields):
        with self.agent.ledger.transaction():
            self.agent.ledger.audit("video.watch", **fields)

    async def execute(self, plan, invocation, cancel):
        agent = self.agent
        start = agent.clock.monotonic()
        deadline = tool_deadline.get()
        limit = self.service.config.get("timeout_s", 600)
        if deadline is not None:
            limit = min(limit, deadline - start - 60)
        status = "timeout"
        child = cancel.child()
        tasks = []
        try:
            if limit >= 30:
                job = asyncio.create_task(self._watch(invocation, child, start + limit))
                timer = asyncio.create_task(agent.clock.sleep(limit))
                stop = asyncio.create_task(cancel.wait())
                tasks = [job, timer, stop]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                cancel.raise_if_cancelled()
                if job in done and timer not in done:
                    status = await job
                else:
                    child.cancel("timeout")
        except asyncio.CancelledError:
            if cancel.reason != "deadline" and (
                deadline is None or agent.clock.monotonic() < deadline
            ):
                status = "cancelled"
            raise
        except Exception:
            status = "reader_unavailable"
        finally:
            try:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                reading = self.reading
                await agent.kernel.persist(
                    invocation.trace_id,
                    self._audit,
                    trace_id=invocation.trace_id,
                    status=status,
                    source="link" if self.link else "chat",
                    site=urlsplit(self.url).hostname if self.url else None,
                    fetch_s=self.fetch_s,
                    fetched_bytes=self.fetched_bytes,
                    plugin=self.service.reader,
                    conversation_kind=invocation.conversation.kind,
                    role=invocation.actor.role,
                    duration_s=self.info.duration_s if self.info else None,
                    watched_s=reading.watched_s if reading and status in {"ok", "partial"} else 0,
                    elapsed_s=agent.clock.monotonic() - start,
                    rounds=reading.rounds if reading else 0,
                    frames=reading.frames if reading else 0,
                    usage=reading.usage.model_dump() if reading and reading.usage else None,
                )
            finally:
                if self.owned:
                    self.service.lock.release()
        if status in MESSAGES:
            return ToolResult(
                call_id=self.call.call_id,
                status="error",
                content=(
                    "这个链接里的视频没能下载下来"
                    if self.link and status == "fetch_failed"
                    else MESSAGES[status]
                ),
                error={"code": status, "message": ""},
                data={},
            )
        text = reading.text
        if status == "partial":
            text = (
                f"视频共 {minutes(self.info.duration_s)} 分钟，只看了前 {minutes(reading.watched_s)} 分钟\n"
                + text
            )
        title = "视频"
        data = {"duration_s": self.info.duration_s, "watched_s": reading.watched_s}
        content = text
        if meta := self.link_info:
            self.key = meta.url
            name = meta.title or urlsplit(meta.url).hostname
            title = "视频：" + name
            data["uploader"] = meta.uploader
            author = f"，作者{meta.uploader}" if meta.uploader else ""
            header = f"视频《{name}》{author}，{duration(self.info.duration_s)}"
            if meta.entries > 1:
                header += f"\n这个链接里有 {meta.entries} 个视频，只看了第 1 个"
            content = header + "\n" + text
        else:
            data["sender"] = self.sender
        return ToolResult(
            call_id=self.call.call_id,
            status="ok",
            content=content,
            data=data,
            material=Material(url=self.key, title=title, text=text),
        )

    async def _watch(self, inv, cancel, until):
        service = self.service
        agent = self.agent
        queued = service.lock.locked()
        await service.lock.acquire()
        self.owned = True
        remaining = await agent.kernel.persist(inv.trace_id, service.remaining)
        if remaining < 10:
            return "daily_limit"
        if queued and until - agent.clock.monotonic() < 30:
            return "timeout"
        maximum = service.config.get("max_mb", 200) * 1024**2
        self.conversation = inv.conversation
        seconds = min(remaining, service.config.get("max_seconds", 1200))
        if self.link:
            if not self.url:
                return "link_rejected"
            if not service.links_enabled():
                return "fetcher_unavailable"
            folder = contained(agent.host.home, service.folder)
            folder.mkdir(parents=True, exist_ok=True)
            directory = folder / (uuid4().hex + ".download")
            try:
                return await link_video.download(
                    self, directory, self.url, seconds, maximum, cancel
                )
            finally:
                if self.download_created:
                    await asyncio.to_thread(service.cleanup, directory)
        started = agent.clock.monotonic()
        channel = agent.kernel.delivery.channels.get(inv.conversation.channel_id)
        if not channel or not channel.features().supports_video_fetch:
            return "unsupported"
        if not service.available(inv.actor, inv.conversation):
            return "reader_unavailable"
        try:
            media = await channel.fetch_media(self.part, cancel, max_bytes=maximum)
        except MediaTooLarge:
            return "too_large"
        except Exception as exc:
            return (
                "unsupported"
                if isinstance(exc, ValueError) and str(exc) == "unsupported"
                else "fetch_failed"
            )
        finally:
            self.fetch_s = agent.clock.monotonic() - started
        self.fetched_bytes = len(media.data)
        if len(media.data) > maximum:
            return "too_large"
        cancel.raise_if_cancelled()
        folder = contained(agent.host.home, service.folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (uuid4().hex + ".video")
        try:
            writing = asyncio.create_task(asyncio.to_thread(_write, path, media.data))
            try:
                await asyncio.shield(writing)
            finally:
                await writing
            video = VideoFile(path=path, media_type=media.media_type, size_bytes=len(media.data))
            del media

            return await self.read_file(video, seconds, cancel)
        finally:
            await asyncio.to_thread(_remove, path)

    async def read_file(self, video, seconds, cancel):
        agent = self.agent
        service = self.service
        try:

            async def invoke(method, *args):
                cancel.raise_if_cancelled()
                return await agent.host.invoke(
                    agent.cid,
                    service.reader,
                    "video_reader",
                    "video_reader",
                    video,
                    cancel,
                    *args,
                    method=method,
                    scene=self.conversation.scene,
                    conversation_id=self.conversation.conversation_id,
                )

            self.info = await invoke("probe")
            length = min(self.info.duration_s, seconds)
            reading = await invoke("read", self.call.arguments.get("question", ""), length)
            if reading.watched_s > length:
                return "model_error"
            self.reading = reading
            return "partial" if reading.watched_s < self.info.duration_s else "ok"
        except PluginUnavailable:
            return "reader_unavailable"
        except ValueError as exc:
            return str(exc) if str(exc) in {"unreadable", "model_error"} else "reader_unavailable"
