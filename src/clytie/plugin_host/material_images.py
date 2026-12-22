"""Host-only verification for images returned with single-source material."""

from contextvars import ContextVar
from datetime import datetime
from functools import partial

from pydantic import Field

from clytie.sdk import AssetQuotaExceeded, Cancelled
from clytie.sdk.types import ToolResult

from .invocations import ACQUIRED, current_writes
from .support import timed

# The kernel may cap a tool or reuse an earlier task deadline.
tool_deadline = ContextVar("tool_deadline", default=None)
image_task_deadline = ContextVar("image_task_deadline", default=None)
RESULT_RESERVE_S = 1


class HostedToolResult(ToolResult):
    # Only the ledger persists these observations, separately from the SDK result.
    web_images_acquired_at: datetime | None = Field(default=None, exclude=True)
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


def inspect_image(store, cid, ref, limit):
    from clytie.agent.vision import normalize_image

    resolved = store.resolve(store.snapshot(), cid, ref.asset_id)
    if ref.size > limit or ref.size != resolved.registration.size:
        return None
    data = store.read_resolved(resolved)
    try:
        image = normalize_image(data, limit, flatten_apng=True, static_gif_png=True)
    except Exception:
        # A decoder failure is local to this image. Storage and publication
        # faults must reach the normal tool failure path.
        return None
    return image, image.data != data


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
    refs, first_frames = [], []
    over_quota = False
    for ref in sources:
        try:
            frame.check()
            remaining = deadline - host.clock.monotonic()
            if remaining <= 0:
                break
            inspect = partial(inspect_image, store, frame.cid, ref, fetcher.max_bytes)
            decoded = await fetcher.inspect_outgoing(
                inspect, frame.call.cancel, timeout_s=remaining
            )
            if decoded is None:
                continue
            image, converted = decoded
            if converted:
                remaining = deadline - host.clock.monotonic()
                if remaining <= 0:
                    break
                ref = await timed(
                    store.put_web(
                        frame.cid,
                        image.data,
                        image.media_type,
                        "material_image",
                        active=frame.check,
                    ),
                    host.clock,
                    remaining,
                )
            frame.check()
            refs.append(ref.model_copy(update={"media_type": image.media_type}))
            first_frames.append(image.first_frame)
        except AssetQuotaExceeded:
            over_quota = True
        except Cancelled:
            if frame.call.cancel.reason != "deadline":
                raise
            break
        except TimeoutError:
            break

    if frame.call.cancel.reason != "deadline":
        frame.check()
    rejected = len(sources) - len(refs)
    content = result.content
    if over_quota:
        content += "\n网页图片缓存额度不足，本次有图片无法保存。"
    if rejected:
        content += f"\n有 {rejected} 张图没能加载"
    return HostedToolResult(
        **{
            **result.model_dump(),
            "content": content,
            "material": result.material.model_copy(update={"images": refs}),
        },
        web_images_acquired_at=writes[ACQUIRED],
        first_frames=tuple(first_frames),
        rejected_images=rejected,
        source_image_bytes=sum(ref.size for ref in sources),
    )
