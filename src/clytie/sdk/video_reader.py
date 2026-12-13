from typing import Protocol, runtime_checkable

from .cancellation import CancelToken
from .types import VideoFile, VideoInfo, VideoReading


@runtime_checkable
class VideoReader(Protocol):
    async def probe(self, video: VideoFile, *, cancel: CancelToken) -> VideoInfo: ...

    async def read(
        self, video: VideoFile, *, question: str, max_seconds: float, cancel: CancelToken
    ) -> VideoReading: ...
