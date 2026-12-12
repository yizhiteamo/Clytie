"""Six hours of synthetic group traffic through the real reply and image pipeline."""

import asyncio
import json
import math
from collections import Counter

from clytie.api.prefix import compare
from clytie.sdk import Transcript
from clytie.sdk.behavior import Respond, Skip
from clytie.sdk.types import AudioPart, ImagePart, MediaContent

from .test_agent import event, finish, make_agent
from .test_agent_materials import ARTICLE, tool_round
from .test_agent_placeholders import with_parts
from .test_background_task_slots import hold_capability
from .test_forward_context import forward
from .test_task_ack import declare_heavy_echo, tool_turn
from .test_vision_image import encoded_image
from .test_voice_intake import pcm, setup_audio
from .test_web_image_context import start_web_reader


async def test_busy_group_prefix(tmp_path, monkeypatch):
    agent, channel, model = await make_agent(
        tmp_path,
        changes={
            "context": {"max_messages": 100, "history_step": 20},
            "vision": {"max_images": 30, "image_step": 10},
            "audio": {"transcriber": "fictional-transcriber"},
            "tasks": {"default_deadline_seconds": 1800},
        },
    )
    agent.features = agent.features.model_copy(update={"supports_images": True})
    features = channel.features().model_copy(update={"supports_media_fetch": True})
    monkeypatch.setattr(channel, "features", lambda: features)

    async def fetch(part, cancel, **kwargs):
        if part.type == "audio":
            return MediaContent(data=pcm(1), media_type="audio/wav")
        return MediaContent(data=encoded_image("PNG", color=part.raw_ref), media_type="image/png")

    async def transcribe(*args):
        return Transcript(text="offline transcript")

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    await start_web_reader(agent, monkeypatch)
    declare_heavy_echo(agent)
    gates, release = hold_capability(agent, monkeypatch)
    started = asyncio.Event()
    echo = next(
        r.implementation for r in agent.host.registrations(agent.cid, "tool") if r.key == "echo"
    )
    execute = echo.execute

    async def draw(*args):
        started.set()
        return await execute(*args)

    monkeypatch.setattr(echo, "execute", draw)
    sent = asyncio.Event()
    send = channel.send

    async def signal(intent, cancel):
        receipt = await send(intent, cancel)
        sent.set()
        return receipt

    monkeypatch.setattr(channel, "send", signal)
    original = agent.host.behavior

    async def behavior(cid, phase, inputs, **kw):
        if phase == "attention":
            return Respond() if index % 4 == 3 else Skip()
        return await original(cid, phase, inputs, **kw)

    monkeypatch.setattr(agent.host, "behavior", behavior)
    total = 0
    quote = None
    try:
        for index in range(300):
            item = event(
                agent,
                f"fictional {index}",
                scene="public_group",
                mention=index % 4 == 3,
                reply_to=quote if index % 40 == 15 else None,
            )
            parts = list(item.message.parts)
            if index % 10 in (0, 3, 7):
                photos = [ImagePart(raw_ref=f"#{index * 3 + j:06x}") for j in range(1 + index % 3)]
                total += len(photos)
                if index % 10 == 7:
                    parts.append(forward(*photos))
                else:
                    parts.extend(photos)
                if index % 40 == 0:
                    quote = item.message.ref
            if index % 60 == 11:
                parts.append(AudioPart(raw_ref="voice"))
            if index == 151:
                model.turns.append(tool_round("read_url", {"url": ARTICLE["url"]}))
            if index == 83:
                model.turns.append(tool_turn())
            sent.clear()
            await agent.receive(with_parts(item, parts))
            if 83 <= index <= 87:
                if index == 83:
                    await started.wait()
                    assert gates
                if index == 87:
                    await sent.wait()
                    assert agent.ledger.health_counts()["tasks"]["running"] == 1
                    release.set()
                    await agent.drain()
            else:
                await agent.drain()
            agent.clock.advance(72)
        folder = agent.prefix_trace.directory / "logs/prefix"
        rows = [
            json.loads(line)
            for p in sorted(folder.glob("*.jsonl"))
            for line in p.read_text("utf8").splitlines()
        ]
        first = [r["segments"] for r in rows if r["round"] == 1]
        assert len(first) == 75
        assert len(rows) == len(model.requests)
        assert any(s["name"] == "supplement" and s["tokens"] for r in rows for s in r["segments"])
        assert any(p.type == "image" for intent in channel.sent for p in intent.parts)
        assert any("offline transcript" in m.model_dump_json() for m in model.requests)
        changes = Counter(compare(a, b)[0] for a, b in zip(first, first[1:]))
        assert set(changes) == {"none", "image_step", "window"}, changes
        assert changes["image_step"] <= math.ceil(total / 10) + changes["window"]
    finally:
        release.set()
        await finish(agent)
