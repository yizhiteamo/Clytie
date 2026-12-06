"""Render the stable conversation prefix and keep transient guidance outside it."""

from dataclasses import dataclass, field
from datetime import datetime

from clytie.sdk.types import ChatMessage, MessageRef, TextPart

from . import reply_references
from .chat_time import history_stamp


def chat(role, text, *, breakpoint=False):
    return ChatMessage(role=role, parts=[TextPart(text=text)], cache_breakpoint=breakpoint)


def aligned_drop(excess, step):
    return ((max(excess, 0) + step - 1) // step) * step


@dataclass
class Line:
    key: str
    at: str
    order: int
    role: str
    body: str
    ref: dict | None
    author: object
    offsets: list
    display_time: datetime
    historical: bool = False
    quote_authors: list = field(default_factory=list)
    quote_start: int | None = None
    media_at: int | None = None

    @property
    def position(self):
        return self.at, self.order


@dataclass
class RenderedWindow:
    messages: list
    authors: list
    targets: str
    shown_keys: set
    last_time: datetime | None
    has_media: bool = False


def layout(history, batch, start, preceding, group):
    window = history[start:]
    if not group:
        return [*window, *batch]
    outside = []
    inside = []
    for line in batch:
        if start and (not window or line.position < window[0].position):
            outside.append(line)
        else:
            inside.append(line)
    merged = sorted([*window, *inside], key=lambda line: line.position)
    return [*merged, *preceding, *outside]


def render_window(history, batch, *, group, number, limits, refs, images, catch_up, zone):
    maximum = limits.get("max_messages", 100)
    step = limits.get("history_step", min(20, maximum))
    single = limits.get("max_single_message_chars", 2000)
    budget = limits.get("max_chars", 20_000)
    start = aligned_drop(len(history) - maximum, step)
    by_key = {line.key: line for line in history} if catch_up else {}
    batch_ids = {line.key for line in batch}
    while True:
        preceding = []
        if catch_up and start and catch_up.before_count:
            cutoff = history[start].position if start < len(history) else None
            old = {line.key for line in batch if cutoff is None or line.position < cutoff}
            recent = []
            for key in catch_up.source_ids:
                if key in old:
                    preceding.extend(recent)
                if key in by_key:
                    recent = [*recent, by_key[key]][-catch_up.before_count :]
            preceding = list({line.key: line for line in preceding}.values())
        ordered = layout(history, batch, start, preceding, group)
        keys = [line.key for line in ordered if line.ref] if number else []
        numbers = {key: i for i, key in enumerate(keys[-reply_references.LABEL_COUNT :], 1)}

        prefixes = {}
        previous = None
        for line in ordered:
            label = f"[#{numbers[line.key]}] " if line.key in numbers else ""
            prefixes[line.key] = label + history_stamp(
                line.display_time, previous, zone, historical=line.historical
            )
            previous = line.display_time

        cost = sum(
            min(single, len(prefixes[line.key]) + len(line.body)) for line in history[start:]
        )
        if cost <= budget:
            break
        start += step

    messages, authors, tails, tail_offsets = [], [], [], []
    positions = {}
    tail_length = 0
    has_media = False
    refs.clear()
    boundary = next((line for line in reversed(ordered) if line.role != "assistant"), None)
    for line in ordered:
        lead = prefixes[line.key]
        text = lead + line.body
        head = chat(line.role, text[:single], breakpoint=line is boundary)
        positions[line.key] = len(messages) + 1
        if line.media_at is not None and (
            line.key in batch_ids or len(lead) + line.media_at < single
        ):
            has_media = True
        messages.append(head)
        if line.author:
            authors.append(line.author)
        if line.quote_start is not None and (
            line.key in batch_ids or len(lead) + line.quote_start < single
        ):
            authors.extend(line.quote_authors)
        if line.key in numbers:
            refs[str(numbers[line.key])] = MessageRef.model_validate(line.ref)
        if images:
            images.register(
                head,
                [
                    (len(lead) + pos, slot)
                    for pos, slot in line.offsets
                    if len(lead) + pos + len("[图片]") <= single
                ],
            )
        if line.key in batch_ids and len(text) > single:
            label = (
                f"[#{numbers[line.key]}]" if line.key in numbers else f"第 {positions[line.key]} 条"
            )
            heading = f"{label}续文：\n"
            start_at = tail_length + (1 if tails else 0) + len(heading)
            tail = text[single:]
            # If the history cut splits an image placeholder, keep its bytes in
            # the user continuation as a separate image, without losing the text.
            for pos, slot in line.offsets:
                at = len(lead) + pos
                if at >= single:
                    tail_offsets.append((start_at + at - single, slot))
                elif at < single < at + len("[图片]"):
                    tail_offsets.append((start_at + len(tail), slot))
                    tail += "[图片]"
            tails.append(heading + tail)
            tail_length = start_at + len(tail)
    if tails:
        continuation = chat("user", "\n".join(tails))
        messages.append(continuation)
        if images:
            images.register(continuation, tail_offsets)
    targets = []
    for line in batch:
        if line.key in numbers:
            targets.append(f"[#{numbers[line.key]}]")
        elif group:
            targets.append(f"第 {positions[line.key]} 条")
    target_text = (
        ("本次要回应的消息：" + "、".join(targets))
        if targets
        else (f"本次要回应最后 {len(batch)} 条入站消息。" if batch else "")
    )
    if preceding:
        context_refs = [
            f"[#{numbers[line.key]}]" if line.key in numbers else f"第 {positions[line.key]} 条"
            for line in preceding
        ]
        target_text += "\n当时在聊的：" + "、".join(context_refs)
    return RenderedWindow(messages, authors, target_text, set(positions), previous, has_media)
