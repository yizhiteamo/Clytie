"""模型显式调用的画图工具；发送、权限与任务状态交给本体。"""

import asyncio
import hashlib

from clytie.sdk.types import AssetRef, Denial, ErrorInfo, Plan, ToolResult

from . import self_reference
from .backend import (
    MAX_IMAGE_BYTES,
    RENDER_SIZES,
    BackendError,
    NamedImageError,
    OpenAIBackend,
    named_image,
    run_cancellable,
)


class ImageTool:
    def __init__(self, plugin, edit=False):
        self.plugin, self.edit = plugin, edit

    def idempotency_key(self, call, inv):
        return hashlib.sha256(
            f"{inv.companion_id}:{inv.trace_id}:{call.call_id}".encode()
        ).hexdigest()

    async def prepare(self, call, inv):
        await self.plugin.ctx.clock.sleep(0)
        prompt = call.arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return Denial(reason_code="invalid_request", message_for_model="需要明确的图片描述。")
        with_self = call.arguments.get("with_self", False)
        if type(with_self) is not bool:
            return Denial(reason_code="invalid_request", message_for_model="with_self 需要布尔值。")
        if with_self and not hasattr(self.plugin.ctx, "appearance"):
            self.audit(True, 0)
            return Denial(
                reason_code="permission_denied", message_for_model=self_reference.NO_PERMISSION
            )
        summary = "根据描述画图"
        data = {"call_id": call.call_id, "prompt": prompt, "source": None, "with_self": with_self}
        if self.edit and inv.images:
            summary = "按指定的聊天图片改图"
            numbers = call.arguments.get("images", ())
            if (
                not isinstance(numbers, (tuple, list))
                or len(numbers) != len(inv.images)
                or any(type(number) is not int or number < 1 for number in numbers)
            ):
                return Denial(
                    reason_code="invalid_request",
                    message_for_model="请写清要使用的聊天图片编号。",
                )
            data["image_numbers"] = list(numbers)
        elif self.edit:
            summary = "修改本会话上一张图"
            history = await self.plugin.ctx.storage.get(self.plugin.history_key(inv)) or []
            if not history:
                return Denial(
                    reason_code="invalid_request", message_for_model="本会话还没有生成的图片。"
                )
            data["source"] = history[-1]["asset_id"]
        return Plan(summary=summary, heavy=True, data=data)

    async def execute(self, plan, inv, cancel):
        cancel.raise_if_cancelled()
        ctx = self.plugin.ctx
        async with self.plugin.tool_lock:
            cancel.raise_if_cancelled()
            await ctx.clock.sleep(0)
            images = []
            if self.edit and inv.images:
                for number, alias in zip(plan.data["image_numbers"], inv.images, strict=True):
                    cancel.raise_if_cancelled()
                    try:
                        ref = await ctx.assets.info(alias.asset_id)
                        data = await ctx.assets.read(alias.asset_id)
                        images.append(await named_image(data, ref.media_type, cancel))
                    except NamedImageError as exc:
                        return self.error(plan, "invalid_request", f"图片 #{number} {exc}。")
                    except (OSError, ValueError, KeyError):
                        return self.error(plan, "invalid_request", f"图片 #{number} 没能加载。")
            elif self.edit:
                source = plan.data["source"]
                history = await ctx.storage.get(self.plugin.history_key(inv)) or []
                if not history or history[-1]["asset_id"] != source:
                    return self.error(plan, "invalid_request")
                try:
                    cancel.raise_if_cancelled()
                    ref = await ctx.assets.info(source)
                    images.append((await ctx.assets.read(source), ref.media_type))
                except (OSError, ValueError, KeyError):
                    return self.error(plan, "invalid_request")
            prompt = plan.data["prompt"]
            with_self = plan.data.get("with_self", False)
            refs = []
            if with_self:
                try:
                    description, refs = await run_cancellable(
                        self_reference.read_current(ctx, self.plugin.self_references, cancel),
                        cancel,
                    )
                except (OSError, ValueError, KeyError):
                    self.audit(True, 0)
                    return self.error(plan, "invalid_request", self_reference.LOAD_FAILED)
                if not (description or refs):
                    self.audit(True, 0)
                    return self.error(plan, "invalid_request", self_reference.NO_APPEARANCE)
                if refs and self.edit and not inv.images and len(images[0][0]) > MAX_IMAGE_BYTES:
                    self.audit(True, 0)
                    return self.error(plan, "invalid_request")
                prompt = self_reference.compose(
                    prompt, description, len(images), len(refs), self.edit
                )
                images.extend(refs)
            cancel.raise_if_cancelled()
            self.audit(with_self, len(refs))
            for index, backend in enumerate(self.plugin.backends):
                try:
                    if refs or (self.edit and inv.images):
                        cancel.raise_if_cancelled()
                        data, media = await backend.edit(prompt, images, cancel, named=True)
                    elif self.edit:
                        data, media = await backend.edit(prompt, images, cancel)
                    else:
                        data, media = await backend.generate(prompt, cancel)
                except BackendError as exc:
                    if (
                        exc.code == "content_refused"
                        and self.plugin.fallback
                        and index + 1 < len(self.plugin.backends)
                    ):
                        cancel.raise_if_cancelled()
                        continue
                    return self.error(plan, exc.code)
                cancel.raise_if_cancelled()
                ref = await ctx.asset_writer.put(data, media, "image-gen")
                key = self.plugin.history_key(inv)
                history = await ctx.storage.get(key) or []
                await ctx.storage.set(key, [*history, ref.model_dump(mode="json")][-5:])
                return ToolResult(
                    call_id=plan.data["call_id"],
                    status="ok",
                    content="图片已生成。",
                    assets=[ref],
                    data={},
                )
            return self.error(plan, "invalid_request")

    def audit(self, with_self, count):
        self.plugin.ctx.log.info("image_gen.references", with_self=with_self, reference_count=count)

    @staticmethod
    def error(plan, code, message=None):
        return ToolResult(
            call_id=plan.data["call_id"],
            status="error",
            content=message or f"图片生成失败：{code}",
            data={},
            error=ErrorInfo(code=code, message=message or code),
        )


class Plugin:
    async def start(self, ctx):
        await ctx.clock.sleep(0)
        self.ctx = ctx
        self.tool_lock = asyncio.Lock()
        self.render_slots = asyncio.Semaphore(4)
        self.self_references = ctx.config.get("self_references", 2)
        if type(self.self_references) is not int or not 1 <= self.self_references <= 4:
            raise ValueError("self_references must be an integer from 1 to 4")
        self.fallback = ctx.config.get("fallback_on_refusal", False)
        self.backends = [OpenAIBackend(ctx, config) for config in ctx.config["backends"]]

    @staticmethod
    def history_key(inv):
        identity = (
            f"{inv.companion_id}:{inv.conversation.channel_id}:{inv.conversation.conversation_id}"
        )
        return "recent-" + hashlib.sha256(identity.encode()).hexdigest()

    def create_draw(self):
        return ImageTool(self)

    def create_edit(self):
        return ImageTool(self, edit=True)

    async def render_service(self, method, args, call):
        cancel = call.cancel
        cancel.raise_if_cancelled()
        references = args.get("references", ())
        size = args.get("size")
        prompt = args.get("prompt")
        if (
            method != "render"
            or not isinstance(size, str)
            or size not in RENDER_SIZES
            or not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt) > 32_000
            or not isinstance(references, (list, tuple))
            or len(references) > 8
        ):
            return {"error": "invalid_request"}
        return await run_cancellable(self._render(prompt, references, size, cancel), cancel)

    async def _render(self, prompt, references, size, cancel):
        async with self.render_slots:
            cancel.raise_if_cancelled()
            images = []
            try:
                for value in references:
                    supplied = AssetRef.model_validate(value)
                    ref = await self.ctx.assets.info(supplied.asset_id)
                    images.append((await self.ctx.assets.read(ref.asset_id), ref.media_type))
                    cancel.raise_if_cancelled()
            except (ValueError, KeyError, OSError):
                return {"error": "invalid_request"}
            for index, backend in enumerate(self.backends):
                try:
                    data, media, usage = await backend.render(prompt, images, size, cancel)
                except BackendError as exc:
                    if (
                        exc.code == "content_refused"
                        and self.fallback
                        and index + 1 < len(self.backends)
                    ):
                        cancel.raise_if_cancelled()
                        continue
                    return {"error": exc.code}
                cancel.raise_if_cancelled()
                asset = await self.ctx.asset_writer.put(data, media, "image-gen")
                result = {"asset": asset.model_dump(mode="json")}
                if usage:
                    result["usage"] = usage
                return result
        return {"error": "invalid_request"}

    async def stop(self):
        await self.ctx.clock.sleep(0)
