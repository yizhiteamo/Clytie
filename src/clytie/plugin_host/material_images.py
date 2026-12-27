"""Host-only verification for images returned with single-source material."""

import asyncio
from contextvars import ContextVar
from functools import partial

from pydantic import Field

from clytie.sdk import Cancelled
from clytie.sdk.context import ServiceUnavailable
from clytie.sdk.types import ToolResult

from .invocations import current_cache, current_writes
from .isolated import IsolatedPackage
from .support import timed

# The kernel may cap a tool or reuse an earlier task deadline.
tool_deadline = ContextVar("tool_deadline", default=None)
RESULT_RESERVE_S = 1


class HostedToolResult(ToolResult):
    # Download addresses are reply-local, never part of the SDK or ledger result.
    image_urls: tuple[str, ...] = Field(default=(), exclude=True, repr=False)
    shareable: bool = Field(default=False, exclude=True)
    cached: bool = Field(default=False, exclude=True)
    first_frames: tuple[bool, ...] = Field(default=(), exclude=True)
    rejected_images: int = Field(default=0, exclude=True)
    source_image_bytes: int = Field(default=0, exclude=True)
    invocation_id: str | None = Field(default=None, exclude=True)

    def model_copy(self, *, update=None, deep=False):
        observations = {
            key: getattr(self, key)
            for key, field in type(self).model_fields.items()
            if field.exclude
        }
        return super().model_copy(update={**observations, **(update or {})}, deep=deep)


def inspect_image(store, cid, ref, limit, cache):
    from clytie.agent.vision import normalize_image

    if cache:
        return normalize_image(cache.read(ref), limit, flatten_apng=True)
    resolved = store.resolve(store.snapshot(), cid, ref.asset_id)
    if ref.size > limit or ref.size != resolved.registration.size:
        raise ValueError("too_large")
    return normalize_image(store.read_resolved(resolved), limit, flatten_apng=True)


async def verify_material(host, runtime, frame, result, deadline):
    sources = result.material.images
    writes = current_writes(runtime.companion_id, runtime.manifest.id)
    if frame is None or writes is None or any(writes.get(ref.asset_id) != ref for ref in sources):
        raise ValueError("invalid_material_image_source")
    kernel_deadline = tool_deadline.get()
    if kernel_deadline is not None:
        deadline = min(deadline, kernel_deadline)
    deadline -= RESULT_RESERVE_S
    fetcher = host.material_image_fetcher(frame.cid)
    store = host.asset_store
    cache = current_cache(frame.cid, runtime.manifest.id)
    track = runtime.plugin.track_io if isinstance(runtime.plugin, IsolatedPackage) else None
    refs, first_frames, image_urls = [], [], []
    failures = set()
    for ref in sources:
        address = frame.image_urls.get(ref.asset_id)
        stage = "读取或解码失败"
        try:
            frame.check()
            remaining = deadline - host.clock.monotonic()
            if remaining <= 0:
                break
            inspect = partial(inspect_image, store, frame.cid, ref, fetcher.max_bytes, cache)
            image = await fetcher.inspect_outgoing(
                inspect,
                frame.call.cancel,
                timeout_s=remaining,
                track=track,
            )
            if image.first_frame:
                remaining = deadline - host.clock.monotonic()
                if remaining <= 0:
                    break
                stage = "首帧写入失败"
                saving = (
                    cache.put(image.data, image.media_type, "web_cache", source=ref)
                    if cache
                    else store.put(
                        frame.cid, image.data, image.media_type, "material_image", inbound_only=True
                    )
                )
                ref = await timed(
                    asyncio.shield(track(saving)) if track else saving, host.clock, remaining
                )
            frame.check()
            # 解码或写入可能先于已到期的计时协程交回结果。
            if host.clock.monotonic() >= deadline:
                break
            refs.append(ref.model_copy(update={"media_type": image.media_type}))
            first_frames.append(image.first_frame)
            if address and cache:
                image_urls.append(address)
        except Cancelled:
            if frame.call.cancel.reason != "deadline":
                raise
            break
        except TimeoutError:
            if host.clock.monotonic() >= deadline or frame.call.cancel.reason == "deadline":
                break
            failures.add(stage)
        except ServiceUnavailable as exc:
            failures.add("缓存空间不足" if exc.args == ("web_cache_full",) else stage)
        except Exception:
            # A corrupt or unavailable image does not invalidate the page's text.
            failures.add(stage)

    if frame.call.cancel.reason != "deadline":
        frame.check()
    rejected = len(sources) - len(refs)
    content = result.content
    if cache:
        content += f"\n随资料附上 {len(refs)} 张"
        if failures:
            content += "（" + "、".join(sorted(failures)) + "）"
    if rejected:
        content += f"\n有 {rejected} 张图没能加载"
    return HostedToolResult(
        **{
            **result.model_dump(),
            "content": content,
            "material": result.material.model_copy(update={"images": refs}),
        },
        image_urls=tuple(image_urls),
        cached=cache is not None,
        first_frames=tuple(first_frames),
        rejected_images=rejected,
        source_image_bytes=sum(ref.size for ref in sources),
    )
