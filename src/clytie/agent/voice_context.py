"""Project voice parts for a model request without changing the sender's event."""

from clytie.kernel.transcripts import transcript
from clytie.sdk.types import TextPart

VOICE_REMINDER = "[语音：…] 是对方发的语音，你听到的就是这些内容。自动识别可能有听错的字。"
_LABELS = {
    "pending": "还没听完",
    "no_speech": "没有听到说话",
    "too_long": "太长了，没有听",
}


class VoiceProjection:
    def __init__(self, media):
        self.media = media
        self.rendered = set()

    def parts(self, record_id, parts, *, for_query=False):
        if not self.media:
            return parts
        projected = []
        for index, part in enumerate(parts):
            if part.type == "audio" and (row := self.media.get((record_id, index, -1))):
                words = transcript(row)
                if for_query:
                    part = TextPart(text=words)
                else:
                    label = words or _LABELS.get(row["status"], "没听清")
                    part = TextPart(text=f"[语音：{label}]")
                    if words:
                        self.rendered.add(part.text)
            projected.append(part)
        return projected

    def needs_reminder(self, messages):
        if not self.rendered:
            return False
        for msg in messages:
            for part in msg.parts:
                if part.type != "text" or "[语音：" not in part.text:
                    continue
                # A history budget may cut through the last transcript in this message.
                tail = part.text.rsplit("[语音：", 1)[1]
                if any(
                    label in part.text or (tail and label.startswith("[语音：" + tail))
                    for label in self.rendered
                ):
                    return True
        return False
