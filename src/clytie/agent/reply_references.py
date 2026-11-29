"""Stable group labels and the exact references offered in one reply request."""

import re

from clytie.sdk.types import MessageRef

RULE = (
    "在群里回复时，如果主要回应某条消息，在回复开头用 [回复 #n] 标出那条消息的序号。"
    "没有特定回应对象时不用标记。正文中不要写序号。"
)
MARK = re.compile(r"[\[【]\s*(?:(?P<reply>回复)\s*(?:[:：]\s*)?)?[#＃](?P<number>[0-9]+)\s*[\]】]")
LABEL_COUNT = 9999


class ReplyReferences:
    def __init__(self, refs):
        self.refs = refs
        self.order = None
        self.numbers = {}

    def start(self, rows, conversation):
        messages = (
            row
            for row in rows
            if row["conversation_id"] == conversation.conversation_id
            and row["channel_id"] == conversation.channel_id
            and row.get("message")
        )
        self.order = {row["event_id"]: i for i, row in enumerate(messages)}

    def select(self, candidates):
        if self.order is None:
            return
        times = {key: at for key, at in candidates if key in self.order}
        latest = sorted(times, key=lambda key: (times[key], self.order[key]))[-LABEL_COUNT:]
        # Process oldest first so the newer message owns every colliding fixed number.
        winners = {self.order[key] % LABEL_COUNT + 1: key for key in latest}
        self.numbers = {key: number for number, key in winners.items()}
        self.refs.clear()

    def line(self, key, ref, text, *, limit=None, remaining=None):
        prefix = ""
        number = self.numbers.get(key)
        if number is not None and ref is not None:
            prefix = f"[#{number}] "
        body = (prefix + text)[:limit]
        if remaining is not None and len(body) > remaining:
            return None
        if prefix:
            self.refs[str(number)] = MessageRef.model_validate(ref)
        return body, len(prefix)


def parse_reply(text, focus, refs):
    first = MARK.match(text.lstrip())
    if first and first["reply"]:
        focus = refs.get(first["number"], focus)
    cleaned, removed = MARK.subn("", text)
    return cleaned.lstrip() if removed else text, focus
