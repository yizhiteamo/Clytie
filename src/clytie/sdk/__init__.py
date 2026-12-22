"""Clytie 插件的唯一公共依赖边界。"""

from .backup import BackupEntry, BackupProvider, BackupRequest, BackupSink, BackupTicket, BackupView
from .cancellation import Cancelled, CancelToken
from .channel import ChannelUnavailable, MediaTooLarge
from .clock import Clock
from .context import (
    AssetQuotaExceeded,
    CredentialUnavailable,
    PluginContext,
    ProcessHandle,
    PublicProxy,
    WebSocketClosed,
)
from .plugin import PluginUnavailable
from .transcriber import AudioTooLong, Transcriber
from .types import (
    QUOTA_UNKNOWN,
    ChannelState,
    FeedFeatures,
    FeedStats,
    FetchedVideo,
    ForwardedMessage,
    ForwardPart,
    LinkVideoInfo,
    ModelSession,
    ProactiveOutcome,
    ProactiveSubmission,
    ReplyImageCandidate,
    Transcript,
    VideoFile,
    VideoInfo,
    VideoReading,
)
from .video_fetcher import VideoFetcher
from .video_reader import VideoReader

__version__ = "0.43.0"
__all__ = [
    "AssetQuotaExceeded",
    "BackupEntry",
    "BackupProvider",
    "BackupRequest",
    "BackupSink",
    "BackupTicket",
    "BackupView",
    "PluginUnavailable",
    "ChannelUnavailable",
    "ChannelState",
    "FeedFeatures",
    "FeedStats",
    "ForwardedMessage",
    "ForwardPart",
    "ModelSession",
    "Transcriber",
    "AudioTooLong",
    "MediaTooLarge",
    "ProcessHandle",
    "ReplyImageCandidate",
    "Transcript",
    "FetchedVideo",
    "LinkVideoInfo",
    "VideoFetcher",
    "PublicProxy",
    "VideoFile",
    "VideoInfo",
    "VideoReader",
    "VideoReading",
    "QUOTA_UNKNOWN",
    "CancelToken",
    "Cancelled",
    "Clock",
    "PluginContext",
    "ProactiveSubmission",
    "ProactiveOutcome",
    "CredentialUnavailable",
    "WebSocketClosed",
    "__version__",
]
