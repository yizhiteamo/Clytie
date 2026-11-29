"""语音转写契约。"""

import math
from typing import Protocol, runtime_checkable

from .cancellation import CancelToken
from .types import MediaContent, Transcript


class AudioTooLong(Exception):
    """解码后的语音超过本次请求的时长上限。"""

    def __init__(self, duration_s: float | None = None):
        super().__init__("audio_too_long")
        if duration_s is not None and (
            type(duration_s) not in (int, float) or not math.isfinite(duration_s) or duration_s < 0
        ):
            raise ValueError("invalid audio duration")
        self.duration_s = duration_s


@runtime_checkable
class Transcriber(Protocol):
    async def transcribe(
        self,
        audio: MediaContent,
        *,
        language: str | None,
        max_seconds: float,
        hints: list[str] = [],
        cancel: CancelToken,
    ) -> Transcript: ...
