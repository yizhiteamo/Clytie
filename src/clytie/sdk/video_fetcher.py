from pathlib import Path
from typing import Protocol, runtime_checkable

from .cancellation import CancelToken
from .types import FetchedVideo, LinkVideoInfo


@runtime_checkable
class VideoFetcher(Protocol):
    async def inspect(self, url: str, *, cancel: CancelToken) -> LinkVideoInfo: ...

    async def fetch(
        self, url: str, *, directory: Path, max_seconds: float, max_bytes: int, cancel: CancelToken
    ) -> FetchedVideo: ...
