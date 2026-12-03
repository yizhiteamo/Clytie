"""Host-only verification for images returned with single-source material."""

from functools import partial

from pydantic import Field

from clytie.sdk.types import ToolResult

from .invocations import current_writes


class HostedToolResult(ToolResult):
    # Only the ledger persists these observations, separately from the SDK result.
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
        raise ValueError("too_large")
    return normalize_image(store.read_resolved(resolved), limit, flatten_apng=True)


async def verify_material(host, runtime, frame, result):
    sources = result.material.images
    writes = current_writes(runtime.companion_id, runtime.manifest.id)
    if frame is None or writes is None or any(writes.get(ref.asset_id) != ref for ref in sources):
        raise ValueError("invalid_material_image_source")
    frame.check()
    fetcher = host.material_image_fetcher(frame.cid)
    store = host.asset_store
    refs, first_frames = [], []
    for ref in sources:
        try:
            inspect = partial(inspect_image, store, frame.cid, ref, fetcher.max_bytes)
            # The kernel's tool deadline covers both the slot wait and the decoder.
            image = await fetcher.inspect_outgoing(inspect, frame.call.cancel, timeout_s=None)
            if image.first_frame:
                ref = await store.put(
                    frame.cid, image.data, image.media_type, "material_image", inbound_only=True
                )
            refs.append(ref.model_copy(update={"media_type": image.media_type}))
            first_frames.append(image.first_frame)
        except Exception:
            # A corrupt or unavailable image does not invalidate the page's text.
            continue
        finally:
            frame.check()

    rejected = len(sources) - len(refs)
    content = result.content
    if rejected:
        content += f"\n有 {rejected} 张图没能加载"
    return HostedToolResult(
        **{
            **result.model_dump(),
            "content": content,
            "material": result.material.model_copy(update={"images": refs}),
        },
        first_frames=tuple(first_frames),
        rejected_images=rejected,
        source_image_bytes=sum(ref.size for ref in sources),
    )
