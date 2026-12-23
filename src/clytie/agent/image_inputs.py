"""将这次上下文的图片编号换成只读授权。编号只来自结构化占位。"""

import asyncio
from functools import partial

from clytie.backup.coordination import run_sync
from clytie.kernel.transcripts import media_row
from clytie.plugin_host.invocations import GrantedAsset

from .vision import normalize_image


class InvalidImageInput(ValueError):
    """只向模型报告图片编号。"""


def _verify_sources(ledger, selected):
    for number, slot in selected:
        record, index = slot.key[:2]
        if slot.product:
            invocation = ledger.get("invocation", record)
            refs = ((invocation or {}).get("result") or {}).get("assets") or []
            asset = refs[index] if index < len(refs) else {}
        elif slot.web_host and slot.cache:
            invocation = ledger.get("invocation", record)
            refs = (invocation or {}).get("web_images") or []
            if index >= len(refs) or refs[index]["cache"] != slot.cache.asset_id:
                raise InvalidImageInput(f"图片 #{number} 没能加载")
            continue
        elif slot.web_host:
            invocation = ledger.get("invocation", record)
            material = ((invocation or {}).get("result") or {}).get("material") or {}
            refs = material.get("images") or []
            asset = refs[index] if index < len(refs) else {}
        elif slot.outgoing:
            intent = ledger.get("intent", record)
            parts = (intent or {}).get("parts") or []
            asset = (parts[index].get("asset") or {}) if index < len(parts) else {}
        else:
            row = media_row(ledger, *slot.key)
            asset = (row or {}).get("asset") or {}
        if asset.get("asset_id") != slot.asset.asset_id:
            raise InvalidImageInput(f"图片 #{number} 没能加载")


def _pin_asset(store, snapshot, cid, slot):
    ref = slot.asset
    if slot.cache:
        raw = store.web_cache.read(slot.cache)

        async def temporary():
            return raw

        return GrantedAsset(ref.model_copy(update={"origin": "chat"}), temporary, False)
    resolved = store.resolve(snapshot, cid, ref.asset_id)
    if resolved.registration.appearance_only or ref.size != resolved.registration.size:
        raise ValueError("unavailable")
    if ref.media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        raise ValueError("unsupported")
    if slot.outgoing:
        # Third-party tool products have not passed the inbound vision checks.
        image = normalize_image(store.read_resolved(resolved), ref.size, static_only=True)
        ref = ref.model_copy(update={"media_type": image.media_type})
    else:
        store.verify_resolved(resolved)
    read = partial(asyncio.to_thread, store.read_resolved, resolved)
    return GrantedAsset(ref.model_copy(update={"origin": "chat"}), read, False)


async def resolve_image_inputs(images, numbers, ledger, store, cid, fetcher, cancel):
    by_number = {images.numbers[k]: slot for k, slot in images.slots.items()} if images else {}
    selected = []
    for number in numbers:
        if number not in by_number:
            raise InvalidImageInput(f"没有图片 #{number}")
        slot = by_number[number]
        if not slot.asset or slot.status != "ok":
            raise InvalidImageInput(f"图片 #{number} 没能加载")
        selected.append((number, slot))
    grants = []
    snapshot = None
    for number, slot in selected:
        cancel.raise_if_cancelled()
        try:
            if snapshot is None and not slot.cache:
                snapshot = await asyncio.to_thread(store.snapshot)
            inspect = partial(_pin_asset, store, snapshot, cid, slot)
            if slot.outgoing:
                grant = await fetcher.inspect_outgoing(inspect, cancel)
            else:
                grant = await asyncio.to_thread(inspect)
        except Exception as exc:
            # An unreadable asset or a decoder failure identifies only its chat number.
            raise InvalidImageInput(f"图片 #{number} 没能加载") from exc
        grants.append(grant)
    cancel.raise_if_cancelled()
    # 即使相同内容仍作为别的资产存在，也不能使用已经从账本过期的消息。
    await run_sync(ledger, partial(_verify_sources, ledger), selected)
    return grants
