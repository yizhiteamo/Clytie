"""执行中的工具和服务。子任务可以继承上下文，但不能延长授权的寿命。"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial

from clytie.sdk.context import ServiceCall
from clytie.sdk.types import AssetRef, CurrentAppearance, Plan

from .registry import requires_sdk_at_least

_frame = ContextVar("plugin_invocation", default=(None, False, None))


@dataclass
class ToolAssetWrites:
    cid: str
    pid: str
    refs: dict | None
    use: str
    cancel: object | None

    def check(self):
        if self.refs is None:
            raise PermissionError("expired_invocation")
        if self.cancel is not None:
            self.cancel.raise_if_cancelled()
        if self.use == "ambiguous":
            raise PermissionError("asset_use_required")


def tool_use(runtime, declaration):
    if declaration.get("web_image_source") or declaration.get("asset_use") == "material":
        return "material"
    if declaration.get("light") and requires_sdk_at_least(runtime.manifest, "0.31"):
        return "material"
    if "network.public" in runtime.manifest.data.get("permissions", ()) and not declaration.get(
        "asset_use"
    ):
        return "ambiguous"
    return "product"


ACQUIRED = object()  # Host observation carried with the prepare receipts.


def current_writer(cid, pid):
    writes = _frame.get()[2]
    if writes is not None and (writes.cid, writes.pid) == (cid, pid):
        return writes
    return None


def current_writes(cid, pid):
    writes = current_writer(cid, pid)
    if writes and writes.use == "material":
        writes.check()
        return writes.refs
    return None


@dataclass
class GrantedAsset:
    ref: AssetRef
    read: Callable[[], Awaitable[bytes]]
    product: bool
    valid: Callable[[], bool] | None = None


@dataclass
class Frame:
    cid: str
    pid: str
    call: ServiceCall
    parent: Frame | None = None
    assets: dict[str, GrantedAsset] = field(default_factory=dict)
    active: bool = True
    tool_registration: object | None = None

    def close(self):
        self.active = False
        self.assets.clear()

    def check(self):
        self.call.cancel.raise_if_cancelled()
        if not self.active:
            raise PermissionError("expired_invocation")
        if self.parent is not None:
            self.parent.check()

    def grant(self, asset):
        self.check()
        alias = secrets.token_hex(32)
        self.assets[alias] = asset
        return asset.ref.model_copy(update={"asset_id": alias})

    def lookup(self, asset_id):
        grant = self.assets.get(asset_id)
        if grant is not None:
            self.check()
            if grant.valid and not grant.valid():
                raise KeyError(asset_id)
        return grant

    def tool_result(self, result):
        if not result.assets:
            return result
        refs = []
        for ref in result.assets:
            grant = self.lookup(ref.asset_id)
            if grant is not None and not grant.product:
                raise PermissionError("restricted_asset")
            refs.append(grant.ref if grant is not None else ref)
        return result.model_copy(update={"assets": refs})


def current_frame(cid, pid, *, for_assets=False):
    frame, preparing, _ = _frame.get()
    if preparing and not for_assets:
        return None
    return frame if frame and (frame.cid, frame.pid) == (cid, pid) else None


@contextmanager
def bind(frame, *, preparing=False, writes=None):
    token = _frame.set((frame, preparing, writes))
    try:
        yield
    finally:
        if writes is not None:
            # Inherited tasks cannot add receipts once their stage has returned.
            writes.refs = None
        if frame is not None and not preparing:
            frame.close()
        _frame.reset(token)


class AppearanceReader:
    def __init__(self, host, cid, pid):
        self.host, self.cid, self.pid = host, cid, pid

    async def current(self):
        frame = current_frame(self.cid, self.pid)
        if frame is None or frame.parent is not None:
            raise PermissionError("tool_execution_required")
        frame.check()
        agent = self.host.service_agents.get(self.cid)
        appearance = agent.appearance if agent is not None else None
        refs = []
        for entry in appearance.references if appearance else ():
            if entry.state == "current":
                read = partial(
                    asyncio.to_thread, self.host.asset_store.read_resolved, entry.resolved
                )
                refs.append(frame.grant(GrantedAsset(entry.asset, read, False)))
        return CurrentAppearance(
            description=appearance.description if appearance else "", references=refs
        )


async def transfer(value, source, target, assets, *, products=None):
    """Only complete serialized AssetRefs carry authority. Look up metadata at the source."""
    if isinstance(value, dict) and set(AssetRef.model_fields) <= value.keys():
        ref = AssetRef.model_validate(value)
        grant = source.lookup(ref.asset_id)
        if grant is None:
            actual = await assets.info(ref.asset_id)
            if ref != actual:
                raise ValueError("asset_metadata_mismatch")
            grant = GrantedAsset(actual, partial(assets.read, actual.asset_id), True)
        elif ref != grant.ref.model_copy(update={"asset_id": ref.asset_id}):
            raise ValueError("asset_metadata_mismatch")
        if products is not None and grant.product:
            products.append(grant.ref.asset_id)
        return target.grant(grant).model_dump(mode="json")
    if isinstance(value, dict):
        return {
            k: await transfer(v, source, target, assets, products=products)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [await transfer(v, source, target, assets, products=products) for v in value]
    return value


async def dispatch(
    host,
    runtime,
    registration,
    point,
    args,
    method,
    scene,
    conversation_id,
    caller,
    image_frame,
    prepared_assets,
    model_entry=None,
):
    cid, pid = runtime.companion_id, runtime.manifest.id
    invoke = partial(host._invoke, runtime, registration, point)
    if model_entry is not None:
        # Admission belongs outside the plugin failure handler. The child task
        # may run after a stop, a registration change or an expired deadline.
        with bind(None), model_entry(runtime, registration) as (submitted, observe):
            return await invoke(submitted, method, scene, conversation_id, model_result=observe)
    if point == "tool" and method in {"prepare", "execute"}:
        inv = args[1]
        if image_frame is not None:
            if (
                image_frame.tool_registration is not registration
                or "media.inbound.read" not in runtime.granted_permissions
                or not registration.declaration.get("image_input")
            ):
                raise PermissionError("invalid_image_grant")
            image_frame.check()
        elif inv.images:
            raise PermissionError("invalid_image_grant")
        receipts = dict(prepared_assets or {}) if method == "execute" else {}
        if prepared_assets is not None:
            prepared_assets.clear()
        writes = None
        if "assets.write" in runtime.granted_permissions:
            writes = ToolAssetWrites(
                cid,
                pid,
                receipts,
                tool_use(runtime, registration.declaration),
                args[2]
                if method == "execute"
                else image_frame.call.cancel
                if image_frame
                else None,
            )
        if method == "prepare":
            with bind(image_frame, preparing=True, writes=writes):
                plan = await invoke(args, method, scene, conversation_id)
            if prepared_assets is not None and isinstance(plan, Plan):
                prepared_assets.update(receipts)
            return plan
        call = ServiceCall(inv.trace_id, inv.actor, inv.conversation, args[2])
        frame = image_frame or Frame(cid, pid, call)
        frame.call = call
        with bind(frame, writes=writes):
            result = await invoke(args, method, scene, conversation_id)
            if writes and writes.use == "material" and result.assets:
                raise PermissionError("material_cannot_be_product")
            return frame.tool_result(result)
    contextual = point == "service" and registration.declaration.get("context")
    scope_as = point == "service" and registration.declaration.get("scope_as")
    if point != "service" or not (contextual or scope_as or caller):
        with bind(None):
            return await invoke(args, method, scene, conversation_id)
    if caller is None or caller.cid != cid:
        return {"error": "denied"}
    caller.check()
    agent = host.service_agents.get(cid)
    call = caller.call
    service = Frame(cid, pid, call, parent=caller)
    caller_assets = host.runtimes[cid, caller.pid].ctx.assets
    name, payload = args
    products = []
    usage = {}
    status = "error"
    try:
        if scope_as and (agent is None or not agent.service_allowed(call, scope_as)):
            status = "denied"
            return {"error": "denied"}
        try:
            payload = await transfer(payload, caller, service, caller_assets)
        except (ValueError, OSError, KeyError):
            status = "denied"
            return {"error": "denied"}
        with bind(service):
            service.check()
            params = (name, payload, call) if contextual else (name, payload)
            result = await invoke(
                params, method, call.conversation.scene, call.conversation.conversation_id
            )
            reported = result.get("usage")
            if isinstance(reported, dict):
                usage = {
                    key: reported[key]
                    for key in ("input_tokens", "output_tokens", "total_tokens")
                    if type(reported.get(key)) is int and reported[key] >= 0
                }
            service.check()
            try:
                result = await transfer(
                    result, service, caller, runtime.ctx.assets, products=products
                )
            except (ValueError, OSError, KeyError) as exc:
                raise host.failure_type("invalid_service_asset") from exc
            status = "error" if "error" in result else "ok"
            return result
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    finally:
        if agent is not None:
            await agent.audit_service(
                call.trace_id, pid, registration.key, name, status, products, usage
            )
