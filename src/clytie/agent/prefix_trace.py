"""Run-local, non-reversible summaries of the actual dialogue model requests."""

import asyncio
import hashlib
import hmac
import json
import math
import re
import secrets
from datetime import date, timedelta, timezone
from functools import lru_cache

from PIL import Image

from clytie.plugin_host.snapshots import contained


def image_tokens(width, height, detail):
    # Relative patch estimate, https://developers.openai.com/api/docs/guides/image-cost-calculator
    if detail == "original":
        return math.ceil(math.ceil(width / 32) * math.ceil(height / 32) * 1.2)
    edge, budget = (512, 256) if detail == "low" else (2048, 2500)
    scale = min(1, edge / max(width, height))
    x, y = width * scale / 32, height * scale / 32
    if math.ceil(x) * math.ceil(y) > budget:
        scale = math.sqrt(budget / (x * y))
        x, y = x * scale, y * scale
        align = min(max(1, math.floor(x)) / x, max(1, math.floor(y)) / y)
        x, y = x * align, y * align
    return math.ceil(math.ceil(x - 1e-10) * math.ceil(y - 1e-10) * 1.2)


def text_tokens(text):
    return math.ceil(sum(1 if c.isascii() else 4 for c in text) / 4)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class PrefixTrace:
    def __init__(self, agent, directory):
        self.agent = agent
        self.directory = directory
        self.run = secrets.token_hex(12)
        self.key = secrets.token_bytes(32)
        self.cleaned = self.warned = None
        self.lock = asyncio.Lock()
        self.pending = set()
        self.sizes = lru_cache(maxsize=512)(self.read_size)

    def read_size(self, asset_id):
        store = self.agent.host.asset_store
        resolved = store.resolve(store.snapshot(), self.agent.cid, asset_id)
        with Image.open(resolved.path) as image:
            return image.size

    def digest(self, text):
        return hmac.new(self.key, text.encode(), hashlib.sha256).hexdigest()[:16]

    def segments(self, request, snapshot, config):
        detail = config["image_detail"]
        output = []

        def add(name, value, **fields):
            output.append(
                dict(name=name, hash=self.digest(value), tokens=text_tokens(value), **fields)
            )

        add("config", encode(config))
        add("tools", encode([t.model_dump(mode="json") for t in request.tools]))
        add("callable", encode(request.callable_tools), prefix=False)
        images = snapshot.images
        for name, text in images.head:
            add("head:" + name, text)
        offset = len(request.messages) - snapshot.request_length
        if offset:
            add("head:self_config", request.messages[1].parts[0].text)
        start = offset + 1
        for index, msg in enumerate(request.messages[start:]):
            fields = {}
            if index < len(images.lines):
                name, key, count = images.lines[index]
                fields["id"] = self.digest(key)
            elif index == len(images.lines) and images.continuation:
                name = "continuation"
            elif index + 1 < len(snapshot.source):
                name = "state"
            elif id(msg) in snapshot.task_history.message_ids:
                name = "self" if msg.role == "assistant" else "in"
                key, count = snapshot.task_history.message_ids[id(msg)]
                fields["id"] = self.digest(key)
            elif msg.tool_calls:
                name = "tool_call"
            elif msg.role == "tool":
                name = "tool_result"
            elif msg.role == "user" and any(p.type == "image" for p in msg.parts):
                name = "supplement"
            else:
                name = "state"
            content = [msg.role]
            tokens = attached = 0
            for part in msg.parts:
                if part.type == "image" and part.asset:
                    aid = part.asset.asset_id
                    content.append(["image", aid, detail])
                    attached += 1
                    try:
                        tokens += image_tokens(*self.sizes(aid), detail)
                    except (OSError, ValueError, KeyError):
                        pass
                else:
                    value = part.text if part.type == "text" else part.model_dump_json()
                    tokens += text_tokens(value)
                    content.append(value)
            if msg.tool_calls or msg.tool_call_id:
                tools = encode(
                    [msg.tool_call_id, [t.model_dump(mode="json") for t in msg.tool_calls]]
                )
                content.append(tools)
                tokens += text_tokens(tools)
            if "id" in fields:
                fields.update(attached=attached, placeholders=count - attached)
            output.append(
                dict(name=name, hash=self.digest(encode(content)), tokens=tokens, **fields)
            )
        return output

    def record(self, request, conversation, snapshot, result, attempt, backend="model"):
        days = self.agent.config.get("context", {}).get("prefix_trace_days", 7)
        if not days:
            return
        now = self.agent.clock.now().astimezone(timezone.utc)
        task = self.agent.track(
            self.save(now, days, request, conversation, snapshot, result, attempt, backend)
        )
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def save(self, now, days, *args):
        async with self.lock:
            try:
                await asyncio.to_thread(self.write, now, days, *args)
            except Exception:
                if self.warned != now.date():
                    self.warned = now.date()
                    self.agent.log.warning("prefix.write_failed")

    def write(self, now, days, request, conversation, snapshot, result, attempt, backend="model"):
        binding = self.agent.config["model"]
        if backend != "model":
            binding = binding["fallbacks"][int(backend.split(":")[1]) - 2]
        plugin = binding["plugin"]
        units = self.agent.host.unit_configs.get((self.agent.cid, plugin), ())
        model = next(
            (u["config"] for u in units if u.get("account", "model") == backend),
            binding.get("config", {}),
        )
        config = dict(
            plugin=plugin,
            model=model.get("model"),
            api=model.get("api", "chat_completions"),
            reasoning_effort=model.get("reasoning_effort"),
            prompt_cache=model.get("prompt_cache", False),
            image_detail=model.get("image_detail", "high"),
        )
        usage = result.usage if result else None
        row = dict(
            version=1,
            backend=backend,
            at=now.isoformat(),
            run=self.run,
            conversation=conversation.conversation_id,
            kind=conversation.kind,
            purpose="proactive" if snapshot.proactive else "reply",
            trace=request.trace_id,
            round=snapshot.round_number,
            attempt=attempt,
            plugin=plugin,
            model=config["model"],
            segments=self.segments(request, snapshot, config),
        )
        for field in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens"):
            row[field] = getattr(usage, field, None)
        folder = contained(self.directory, self.directory / "logs" / "prefix")
        folder.mkdir(parents=True, exist_ok=True)
        today = now.date()
        if self.cleaned != today:
            for path in folder.glob("????-??-??.jsonl"):
                if (
                    not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", path.stem)
                    or path.is_symlink()
                    or not path.is_file()
                ):
                    continue
                try:
                    day = date.fromisoformat(path.stem)
                except ValueError:
                    continue
                if day <= today - timedelta(days=days):
                    path.unlink()
            self.cleaned = today
        path = contained(folder, folder / f"{today}.jsonl")
        with path.open("a", encoding="utf-8") as file:
            file.write(encode(row) + "\n")
