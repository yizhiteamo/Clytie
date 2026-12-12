"""无参数构造、先启动后装配的插件入口协议。"""

from typing import Protocol

from .context import PluginContext


class Plugin(Protocol):
    def __init__(self) -> None: ...
    async def start(self, ctx: PluginContext) -> None: ...
    async def stop(self) -> None: ...


class PluginUnavailable(RuntimeError):
    """结构化不可用原因。模型后端无法运行时可用 unavailable。状态和通知不含 message。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message)
