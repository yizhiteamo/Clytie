"""Render untrusted chat transcripts without inferring identities or parsing user text."""

from dataclasses import dataclass, field


@dataclass
class MediaLayout:
    """Structured positions in one message, including any visible quote."""

    images: list = field(default_factory=list)
    videos: list = field(default_factory=list)
    media_at: int | None = None

    def add_quote(self, quote):
        self.images.extend(quote.images)
        self.videos.extend(quote.videos)
        if self.media_at is None:
            self.media_at = quote.media_at


def render_forward(part, zone, render_plain):
    """Return text and offsets of real image parts in depth-first display order."""
    chunks = []
    offsets = []
    length = 0

    def write(text):
        nonlocal length
        chunks.append(text)
        length += len(text)

    def expand(forward, depth):
        if forward.status == "unavailable":
            write("[聊天记录，没能打开]")
            return
        count = f"，共 {forward.total} 条" if forward.total is not None else ""
        if depth == 3:
            write(f"[聊天记录{count}，没有展开]")
            return
        indent = "  " if depth == 2 else ""
        newline = "\n" + indent
        write(f"{indent}[聊天记录{count}]")
        for row in forward.messages:
            stamp = f"（{row.sent_at.astimezone(zone):%m-%d %H:%M}）" if row.sent_at else ""
            name = (row.sender_name or "某人").replace("\n", newline)
            write(f"{newline}{name}{stamp}：")
            for index, child in enumerate(row.parts):
                if child.type == "forward":
                    if depth == 1:
                        write("\n")
                    elif index:
                        write(" ")
                    expand(child, depth + 1)
                    continue
                if index:
                    write(newline if row.parts[index - 1].type == "forward" else " ")
                if child.type == "image":
                    offsets.append(length)
                write(render_plain(row.parts, index).replace("\n", newline))
        if forward.total is not None and forward.total > len(forward.messages):
            write(f"{newline}[后面还有 {forward.total - len(forward.messages)} 条没有展开]")
        write(newline + "[聊天记录结束]")

    expand(part, 1)
    return "".join(chunks), offsets
