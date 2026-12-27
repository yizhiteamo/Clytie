"""仅供选定的离线工具使用。一次执行独占一组下载与获准交回的引用。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from clytie.sdk.context import ServiceUnavailable
from clytie.sdk.types import AssetRef

from .invocations import current_cache, current_frame, current_writes
from .registry import requires_sdk_at_least


@dataclass(frozen=True)
class ImageTool:
    name: str
    limit: Callable

    def __call__(self, config):
        maximum = self.limit(config)
        return type(maximum) is int and 0 <= maximum <= 20


@dataclass
class Download:
    get: int
    http_deadline: float | None = None
    data: tuple[bytes, str] | None = None
    put: int | None = None
    ref: AssetRef | None = None
    revoked: bool = False


class ImageCall:
    def __init__(self, package):
        self.package = package
        runtime = package.runtime
        self.key = runtime.companion_id, runtime.manifest.id
        self.frame = current_frame(*self.key)
        self.limit = package.check.limit(runtime.ctx.config)
        self.downloads: dict[int, Download] = {}
        self.slots = {}
        self.deadline = self.started = None
        self.check()

    def check(self):
        host, runtime = self.package.host, self.package.runtime
        cid, pid = self.key
        frame = current_frame(cid, pid)
        reg = frame.tool_registration if frame else None
        agent = host.service_agents.get(cid)
        if (
            frame is None
            or self.frame is not frame
            or frame.parent is not None
            or reg is None
            or reg.key != self.package.check.name
            or reg.plugin_id != pid
            or reg.implementation.package is not self.package
            or not any(r is reg for r in runtime.registrations)
            or host.runtimes.get(self.key) is not runtime
            or runtime.plugin is not self.package
            or not {"network.public", "assets.write"} <= runtime.granted_permissions
            or not requires_sdk_at_least(runtime.manifest, "0.31")
            or not current_cache(cid, pid)
            or current_cache(cid, pid) is not host.asset_store.web_cache
            or current_writes(cid, pid) is None
            or (
                agent is not None
                and hasattr(agent, "scope_allows")
                and not agent.scope_allows(frame.call.actor, reg.key, frame.call.conversation)
            )
        ):
            raise PermissionError("invalid image call")
        frame.check()

    def restrict(self, deadline):
        if self.deadline is None or deadline < self.deadline:
            self.deadline = deadline
        return self.deadline

    def revoke(self, index):
        for download in self.downloads.values():
            if index in (download.get, download.put):
                download.revoked = True
                download.data = download.ref = None

    def slot(self, branch):
        if type(branch) is not int or branch != len(self.slots) + 1 or branch > self.limit:
            raise ValueError("invalid image slot")
        self.slots[branch] = self.package.clock.monotonic()

    def begin(self, branch, index, sampled, timeout):
        if type(branch) is not int or not 0 <= branch <= self.limit:
            raise ValueError("invalid branch")
        previous = self.downloads.get(branch)
        if previous and (previous.revoked or previous.put is not None or previous.get >= index):
            raise ValueError("closed branch")
        if self.started is None:
            self.started = sampled
        download = self.downloads[branch] = Download(index)
        if branch:
            group = self.restrict(min(self.started + 30, sampled + 15))
            # 解包后已校时。锁前采样固定本图起点，不能因宿主晚处理通知而重置。
            start = min(sampled, self.slots[branch])
            download.http_deadline = min(group, start + min(10, timeout))
        return download.http_deadline

    def received(self, branch, index):
        if type(branch) is not int or type(index) is not int:
            raise ValueError("invalid image receipt")
        download = self.downloads[branch]
        deadline = download.http_deadline
        if download.get != index or deadline is None or download.revoked:
            raise ValueError("unexpected image receipt")
        download.http_deadline = None
        if self.package.clock.monotonic() >= deadline:
            self.revoke(index)
            return False
        return True

    def downloaded(self, branch, index):
        from clytie.agent.vision import image_format

        # Http 在原调用中记录真实 GET 与发起地址，只有对应回调能移走这一份。
        data = self.frame.downloads.pop(asyncio.current_task(), None)
        download = self.downloads[branch]
        if data and download.get == index and not download.revoked and image_format(data[0]):
            download.data = data

    def expired(self, branch):
        return (
            branch and self.deadline is not None and self.package.clock.monotonic() >= self.deadline
        )

    async def put(self, raw, control, index):
        from clytie.agent.vision import image_format

        branch, get, mime, origin = control
        self.check()
        download = self.downloads.get(branch)
        fmt = image_format(raw)
        if (
            type(branch) is not int
            or type(get) is not int
            or not download
            or download.get != get
            or download.http_deadline is not None
            or download.data is None
            or download.revoked
            or origin != self.key[1]
            or not fmt
            or mime != "image/" + fmt.lower()
        ):
            raise ValueError("invalid image download")
        data, download.data = download.data, None
        download.put = index
        if data[0] != raw:
            raise ValueError("wrong image bytes")
        if index in self.package.revoked or self.expired(branch):
            return None, None
        # 仅在已验证的缓存上下文中调用原写入器。传回宿主原始字节，避免再次比较大块副本。
        self.frame.downloads[asyncio.current_task()] = data
        try:
            ref = await self.package.runtime.ctx.asset_writer.put(data[0], mime, origin)
        except ServiceUnavailable as exc:
            if exc.args in (("web_cache_full",), ("web_image_too_large",)):
                return "cache", exc.args[0]
        except Exception:
            pass
        else:
            if (
                not download.revoked
                and index not in self.package.revoked
                and not self.expired(branch)
            ):
                download.ref = ref
                return None, ref.model_dump(mode="json")
            return None, None
        return "write", None

    def validate(self, refs):
        self.check()
        # 只向前消费，允许跳过失败图，拒绝倒序、重复及元数据被修改的引用。
        ordered = (self.downloads[i].ref for i in sorted(self.downloads))
        if any(ref not in ordered for ref in refs):
            raise ValueError("invalid image receipt")
