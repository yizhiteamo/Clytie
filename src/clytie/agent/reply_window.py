"""Render the stable conversation prefix and keep transient guidance outside it."""

from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby

from clytie.sdk.types import ChatMessage, MessageRef, TextPart

from . import link_video, reply_references
from .chat_time import history_stamp
from .video import number_videos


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
    deferred_task: bool = False
    videos: list = field(default_factory=list)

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


def line_prefixes(ordered, numbers, zone):
    prefixes = {}
    previous = None
    for line in ordered:
        label = f"[#{numbers[line.key]}] " if line.key in numbers else ""
        prefixes[line.key] = label + history_stamp(
            line.display_time, previous, zone, historical=line.historical
        )
        previous = line.display_time
    return prefixes, previous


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

        prefixes, previous = line_prefixes(ordered, numbers, zone)
        cost = sum(
            min(single, len(prefixes[line.key]) + len(line.body)) for line in history[start:]
        )
        if cost <= budget:
            break
        start += step

    # A finished commission can share a timestamp with a newer batch. Its
    # original requester precedes that batch, but the result arrived later.
    # Break ties only after clipping so membership and reply targets stay fixed.
    if group and any(line.deferred_task for line in ordered):
        ordered = [
            line
            for _, tied in groupby(ordered, key=lambda row: row.at)
            for line in sorted(tied, key=lambda row: row.deferred_task)
        ]
        prefixes, previous = line_prefixes(ordered, numbers, zone)
    messages, authors, tails, tail_offsets = [], [], [], []
    positions = {}
    tail_length = 0
    tail_videos = []
    video_numbers = images.videos if images else None
    has_media = False
    refs.clear()
    boundary = next((line for line in reversed(ordered) if line.role != "assistant"), None)
    for line in ordered:
        lead = prefixes[line.key]
        text = lead + line.body
        if images and images.video_links is not None:
            # The continuation contains the rest of every current message.
            limit = None if line.key in batch_ids else single
            images.video_links.update(link_video.urls(text, limit))
        visible_offsets = [
            (len(lead) + pos, slot)
            for pos, slot in line.offsets
            if len(lead) + pos + len("[图片]") <= single
        ]
        videos = [
            (len(lead) + pos, key, part)
            for pos, key, part in line.videos
            if len(lead) + pos + len("[视频]") <= single
        ]
        body, visible_offsets = number_videos(text[:single], visible_offsets, videos, video_numbers)
        head = chat(line.role, body, breakpoint=line is boundary)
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
            images.register(head, visible_offsets)
            kind = "self" if line.role == "assistant" else "in"
            images.lines.append(
                ("batch" if line.key in batch_ids else kind, line.key, len(visible_offsets))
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
            for pos, key, part in line.videos:
                at = len(lead) + pos
                if at >= single:
                    tail_videos.append((start_at + at - single, key, part))
                elif at < single < at + len("[视频]"):
                    tail_videos.append((start_at + len(tail), key, part))
                    tail += "[视频]"
            tails.append(heading + tail)
            tail_length = start_at + len(tail)
    if tails:
        tail, tail_offsets = number_videos(
            "\n".join(tails), tail_offsets, tail_videos, video_numbers
        )
        continuation = chat("user", tail)
        messages.append(continuation)
        if images:
            images.continuation = True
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
