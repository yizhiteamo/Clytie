"""平台契约；入站归一化由平台内部完成。"""

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Protocol, runtime_checkable

from .cancellation import CancelToken
from .plugin import PluginUnavailable
from .types import AssetRef, ChannelFeatures, DeliveryIntent, EventEnvelope, FeedVisibility, Receipt


@runtime_checkable
class Channel(Protocol):
    """supports_membership 为真时，另提供 async is_member(conversation_id, actor_id) -> bool | None。

    async fetch_media(part: MediaPart, cancel) -> MediaContent 可取回媒体内容。
    supports_media_fetch 表示支持取图，supports_audio_fetch 表示支持取语音。
    supports_video_fetch 表示支持按需取视频。取语音或视频时传入关键字 max_bytes，超过上限时抛 MediaTooLarge。
    supports_history 为真时，另提供 async history(conversation_id, *, after, limit, cancel)
    返回按发送时间排列的 EventEnvelope 列表。以上方法均为可选扩展。
    """

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    def events(self) -> AsyncIterator[EventEnvelope]: ...

    async def send(self, intent: DeliveryIntent, cancel: CancelToken) -> Receipt: ...

    async def react(self, intent: DeliveryIntent, cancel: CancelToken) -> Receipt: ...

    def features(self) -> ChannelFeatures: ...


class ChannelUnavailable(PluginUnavailable):
    """平台连接阶段的结构化失败。"""


class MediaTooLarge(Exception):
    """平台返回的媒体内容超过本次请求的字节上限。"""


class FeedChannel(Channel, Protocol):
    """声明 feed 的平台提供的可选扩展。"""

    async def post_feed(
        self,
        intent_id: str,
        text: str,
        images: list[AssetRef],
        visibility: FeedVisibility,
        cancel: CancelToken,
    ) -> Receipt: ...

    async def delete_feed(self, intent_id: str, post_id: str, cancel: CancelToken) -> Receipt: ...


class HistoryChannel(Channel, Protocol):
    """声明 supports_history 的平台提供的可选扩展。"""

    async def history(
        self, conversation_id: str, *, after: datetime, limit: int, cancel: CancelToken
    ) -> list[EventEnvelope]: ...


def channel_state(channel):
    """兼容没有实现可选状态查询的旧插件；不探测网络。"""
    from .types import ChannelState

    return channel.state() if callable(getattr(channel, "state", None)) else ChannelState()
