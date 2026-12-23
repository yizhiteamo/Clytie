"""Search and read capabilities run within the invoking chat record."""

from clytie.sdk import PluginUnavailable
from clytie.sdk.types import Plan, ToolResult

from .pages import WebError, fetch
from .search import OpenAISearch


class WebTool:
    def __init__(self, plugin, search, *, heavy=False):
        self.heavy = heavy
        self.plugin, self.search = plugin, search

    def idempotency_key(self, call, inv):
        return call.call_id

    async def prepare(self, call, inv):
        return Plan(
            summary="搜索网页图片" if self.heavy else "搜索资料" if self.search else "阅读网页",
            heavy=self.heavy,
            data={"call_id": call.call_id, **call.arguments},
        )

    async def execute(self, plan, inv, cancel):
        cancel.raise_if_cancelled()
        args = plan.data
        try:
            if self.search:
                material = await self.plugin.backend.search(
                    args["query"], args.get("recent_days"), args.get("max_results", 5)
                )
                content = material.text
            else:
                material, found, attempted = await fetch(self.plugin.ctx, args["url"])
                count = len(material.images)
                content = (
                    f"页面中找到 {found} 张图，随资料附上 {count} 张，"
                    f"超出上限没取 {found - attempted} 张，有 {attempted - count} 张图没能加载（下载失败）。\n{material.text}"
                )
        except WebError as exc:
            return ToolResult(
                call_id=args["call_id"],
                status="error",
                content=exc.message,
                data={},
                error={"code": exc.code, "message": exc.message},
            )
        cancel.raise_if_cancelled()
        return ToolResult(
            call_id=args["call_id"], status="ok", content=content, material=material, data={}
        )


class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        if ctx.config.get("backend", "openai") != "openai":
            raise PluginUnavailable("invalid_configuration")
        self.backend = OpenAISearch(ctx)

    async def stop(self):
        pass

    def create_read(self):
        return WebTool(self, False)

    def create_find(self):
        return WebTool(self, True, heavy=True)

    def create_search(self):
        return WebTool(self, True)
