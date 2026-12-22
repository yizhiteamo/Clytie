"""将这次上下文的图片编号换成只读授权。编号只来自结构化占位。"""

import asyncio
from contextlib import nullcontext
from datetime import datetime
from functools import partial

from clytie.backup.coordination import run_sync
from clytie.kernel.transcripts import media_row
from clytie.plugin_host.invocations import GrantedAsset

from .vision import normalize_image


class InvalidImageInput(ValueError):
    """只向模型报告图片编号。"""


def _from_web(slot):
    return slot.web_host or (
        slot.outgoing and not slot.product and slot.delivery_source is not None
    )


def _verify_sources(ledger, selected, *, scope=None):
    linked = [s for _, s in selected if _from_web(s)]
    valid = scope.readable(linked) if linked and scope else {}
    for number, slot in selected:
        record, index = slot.key[:2]
        if slot.product:
            invocation = ledger.get("invocation", record)
            refs = ((invocation or {}).get("result") or {}).get("assets") or []
            asset = refs[index] if index < len(refs) else {}
        elif _from_web(slot):
            if slot.key not in valid:
                raise InvalidImageInput(f"图片 #{number} 没能加载")
            continue
        elif slot.outgoing:
            intent = ledger.get("intent", record)
            parts = (intent or {}).get("parts") or []
            asset = (parts[index].get("asset") or {}) if index < len(parts) else {}
        else:
            row = media_row(ledger, *slot.key)
            asset = (row or {}).get("asset") or {}
        if asset.get("asset_id") != slot.asset.asset_id:
            raise InvalidImageInput(f"图片 #{number} 没能加载")

    # Use the requesting record, not the original image's task or retention.
    deadline = None
    if linked and scope and scope.trace:
        record = ledger.get("record", scope.trace)
        if record["deadline"]:
            deadline = datetime.fromisoformat(record["deadline"])
    return valid, deadline


def _pin_asset(store, snapshot, cid, slot):
    ref = slot.asset
    resolved = store.resolve(snapshot, cid, ref.asset_id)
    if (
        resolved.registration.appearance_only
        and not (_from_web(slot) and resolved.registration.web)
    ) or ref.size != resolved.registration.size:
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


async def resolve_image_inputs(
    images, numbers, ledger, store, cid, fetcher, cancel, *, scope=None, grant_alias=None
):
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
            if snapshot is None:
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
    linked = [(n, s) for n, s in selected if _from_web(s)]
    if linked and (not scope or not await scope.admitted()):
        raise InvalidImageInput(f"图片 #{linked[0][0]} 没能加载")
    valid, deadline = await run_sync(
        ledger, partial(_verify_sources, ledger, scope=scope), selected
    )
    cancel.raise_if_cancelled()
    # Validate the whole batch before the caller grants even its first alias.
    if linked and not scope.still_admitted():
        raise InvalidImageInput(f"图片 #{linked[0][0]} 没能加载")
    with scope.reads.lock if linked else nullcontext():
        for number, slot in linked:
            if not scope.current_request() or not valid[slot.key].current(scope, slot):
                raise InvalidImageInput(f"图片 #{number} 没能加载")
        if deadline is not None and scope.agent.clock.now() >= deadline:
            cancel.cancel("deadline")
        cancel.raise_if_cancelled()
        for grant, (_, slot) in zip(grants, selected):
            if _from_web(slot):
                grant.valid = lambda source=valid[slot.key], slot=slot: (
                    scope.current_request()
                    and scope.still_admitted()
                    and source.current(scope, slot)
                )
        return [grant_alias(item) for item in grants] if grant_alias else grants
