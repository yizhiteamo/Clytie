"""B12 voice intake with generated audio, fake transcriber and simulated time."""

import asyncio
import io
import wave

import pytest

from clytie.kernel.ledger import SCHEMA_VERSION, encode
from clytie.kernel.migration import LedgerRuntime
from clytie.kernel.transcripts import media_row
from clytie.sdk import AudioTooLong, MediaTooLarge, Transcript
from clytie.sdk.behavior import Skip
from clytie.sdk.types import AudioPart, MediaContent

from .test_agent import event, finish, make_agent


def pcm(seconds):
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setparams((1, 1, 8000, 0, "NONE", ""))
        writer.writeframes(b"x" * (8000 * seconds))
    return out.getvalue()


def voice(agent, refs=("fictional-audio",), **kw):
    incoming = event(agent, **kw)
    parts = [AudioPart(raw_ref=r) for r in refs]
    return incoming.model_copy(
        update={"message": incoming.message.model_copy(update={"parts": parts})}
    )


def media(agent, message, index=0):
    return media_row(agent.ledger, message.event_id, index)


def setup_audio(agent, channel, monkeypatch, fetch, transcribe, *, active=True):
    features = channel.features().model_copy(update={"supports_audio_fetch": True})
    monkeypatch.setattr(channel, "features", lambda: features)
    monkeypatch.setattr(channel, "fetch_media", fetch, raising=False)
    is_active = agent.host.is_active
    invoke = agent.host.invoke

    def enabled(cid, plugin, *args):
        return active if plugin == "fictional-transcriber" else is_active(cid, plugin, *args)

    async def call(cid, plugin, point, key, *args, **kwargs):
        if point == "transcriber":
            assert (plugin, key, kwargs) == (
                "fictional-transcriber",
                "transcriber",
                {"method": "transcribe"},
            )
            return await transcribe(*args)
        return await invoke(cid, plugin, point, key, *args, **kwargs)

    monkeypatch.setattr(agent.host, "invoke", call)
    monkeypatch.setattr(agent.host, "is_active", enabled)
    monkeypatch.setattr(agent.host, "allows_transcription", lambda cid, pid: True)


async def make_voice(tmp_path, **audio):
    return await make_agent(
        tmp_path, changes={"audio": {"transcriber": "fictional-transcriber", **audio}}
    )


@pytest.mark.parametrize(
    ("case", "status", "calls"),
    [
        ("header_too_long", "too_long", 0),
        ("decoded_too_long", "too_long", 1),
        ("unknown_duration", "ok", 1),
        ("too_many_bytes", "too_large", 0),
        ("platform_limit", "too_large", 0),
        ("unsupported", "failed", 0),
        ("platform_failed", "failed", 0),
        ("recognition_failed", "failed", 1),
        ("silence", "no_speech", 1),
    ],
)
async def test_audio_limits_and_failures_continue_attention(
    tmp_path, monkeypatch, case, status, calls
):
    agent, channel, model = await make_voice(tmp_path, max_seconds=5, max_bytes=65_536)
    invocations = []

    async def fetch(part, cancel, *, max_bytes):
        assert max_bytes == 65_536
        if case == "platform_limit":
            raise MediaTooLarge()
        if case == "platform_failed":
            raise RuntimeError("fictional private ref")
        data = {
            "header_too_long": pcm(6),
            "unsupported": b"other format",
            "too_many_bytes": bytes(max_bytes + 1),
        }.get(case, b"\xff\xfb\x90\x64" + bytes(413))
        return MediaContent(data=data, media_type="application/octet-stream")

    async def transcribe(audio, language, maximum, cancel, hints):
        invocations.append(audio.media_type)
        assert maximum == 5 and language is None
        if case == "decoded_too_long":
            raise AudioTooLong(6)
        if case == "recognition_failed":
            raise RuntimeError("fictional private words")
        return Transcript(text="fictional words", duration_s=1, no_speech=case == "silence")

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    incoming = voice(agent)
    await agent.receive(incoming)
    await agent.drain()
    assert media(agent, incoming)["status"] == status
    assert invocations == ["audio/mpeg"] * calls
    assert model.requests
    await finish(agent)


async def test_audio_migration_preserves_media_without_backfilling_old_voice(tmp_path):
    agent, _, _ = await make_agent(tmp_path)
    incoming = voice(agent)
    agent.ledger.claim_inbound(incoming)
    key = encode(["fictional-image", 0])
    previous = {
        "record_id": "fictional-image",
        "part_index": 0,
        "status": "ok",
        "asset_id": "fictional-asset",
    }
    with agent.ledger.transaction():
        agent.ledger.put("inbound_media", key, previous)
        agent.ledger.db.execute("PRAGMA user_version=3")
    clock = agent.clock
    await finish(agent)
    runtime = LedgerRuntime(tmp_path, "companion_a", clock)
    try:
        ledger = await runtime.open()
        assert media_row(ledger, "fictional-image", 0) == {
            **previous,
            "sub_index": -1,
            "transcript": None,
            "duration_s": None,
        }
        assert media_row(ledger, incoming.event_id, 0) is None
        assert ledger.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert list(runtime.snapshots.base.glob("*/snapshot.enc"))
    finally:
        runtime.close()


async def test_audio_admission_boundary_and_unavailable_skip_fetch(tmp_path, monkeypatch):
    agent, channel, model = await make_voice(tmp_path)
    called = []

    async def forbidden(*args, **kw):
        called.append(True)
        raise AssertionError

    setup_audio(agent, channel, monkeypatch, forbidden, forbidden, active=False)
    denied = voice(agent, scene="public_group", cid="fictional-unregistered")
    paused = voice(agent, scene="public_group", role="member")
    monkeypatch.setattr(agent.boundary, "paused", lambda actor: actor.role == "member")
    await agent.receive(denied)
    await agent.receive(paused)
    assert agent.ledger.get("inbound", denied.event_id) is None
    assert agent.ledger.get("inbound", paused.event_id)["reason"] == "boundary_paused"
    assert agent.ledger.rows("inbound_media") == []
    accepted = voice(agent)
    await agent.receive(accepted)
    await agent.drain()
    assert media(agent, accepted)["status"] == "failed"
    assert not called and model.requests and agent.clock.monotonic() == 0
    await finish(agent)


async def test_audio_pending_releases_feed_and_preserves_conversation_order(tmp_path, monkeypatch):
    from clytie.sdk.behavior import Ignore
    from clytie.supervisor.companion import Companion

    agent, channel, _ = await make_voice(tmp_path, language="zh")
    pending = asyncio.Event()

    async def fetch(part, cancel, *, max_bytes):
        return MediaContent(data=pcm(1), media_type="audio/ogg")

    async def transcribe(audio, language, maximum, cancel, hints):
        assert (audio.media_type, language) == ("audio/wav", "zh")
        await pending.wait()
        return Transcript(text="fictional transcript")

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    heard = []
    behavior = agent.host.behavior

    async def before(cid, phase, arg, **kw):
        if phase == "before_attention":
            heard.append(arg[0].event_id)
            return Ignore()
        return await behavior(cid, phase, arg, **kw)

    monkeypatch.setattr(agent.host, "behavior", before)
    runtime = Companion(tmp_path, agent.cid, agent.clock)
    runtime.agent = agent
    first, second, other = voice(agent), event(agent), event(agent, scene="public_group")

    async def incoming():
        for item in (first, second, other):
            yield item

    monkeypatch.setattr(channel, "events", incoming, raising=False)
    await runtime.consume(channel)
    assert heard == [other.event_id]
    assert media(agent, first)["status"] == "pending"
    pending.set()
    await agent.drain()
    assert heard == [other.event_id, first.event_id, second.event_id]
    assert media(agent, first)["transcript"] == "fictional transcript"
    await finish(agent)


async def test_audio_deadline_discards_late_text_and_continues_message(tmp_path, monkeypatch):
    agent, channel, model = await make_voice(tmp_path, timeout_s=5)
    recognizing = asyncio.Event()
    late = asyncio.Event()

    async def fetch(part, cancel, *, max_bytes):
        return MediaContent(data=pcm(1), media_type="audio/wav")

    async def transcribe(audio, language, maximum, cancel, hints):
        recognizing.set()
        try:
            await late.wait()
        except asyncio.CancelledError:
            await late.wait()
        return Transcript(text="fictional late result")

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    incoming = voice(agent)
    task = asyncio.create_task(agent.receive(incoming))
    await recognizing.wait()
    assert not model.requests
    await agent.clock.advance_and_drain(5)
    await task
    assert media(agent, incoming)["status"] == "failed"
    late.set()
    await agent.drain()
    assert media(agent, incoming)["transcript"] is None and model.requests
    await finish(agent)


async def test_audio_two_downloads_and_single_fifo_transcriber(tmp_path, monkeypatch):
    agent, channel, _ = await make_voice(tmp_path)
    refs = ("first", "second", "third", "fourth")
    gates = {r: asyncio.Event() for r in refs}
    decode = {r: asyncio.Event() for r in refs}
    fetch_order, transcribe_order = [], []
    active_fetch, active_decode = 0, 0

    async def fetch(part, cancel, *, max_bytes):
        nonlocal active_fetch
        r = part.raw_ref
        fetch_order.append(r)
        active_fetch += 1
        assert active_fetch <= 2
        await gates[r].wait()
        active_fetch -= 1
        return MediaContent(data=pcm(1) + r.encode(), media_type="audio/ogg")

    async def transcribe(audio, language, maximum, cancel, hints):
        nonlocal active_decode
        r = audio.data[len(pcm(1)) :].decode()
        active_decode += 1
        assert active_decode == 1
        transcribe_order.append(r)
        await decode[r].wait()
        active_decode -= 1
        return Transcript(text=r)

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    incoming = voice(agent, refs)
    task = asyncio.create_task(agent.receive(incoming))
    await agent.clock.drain(128)
    assert fetch_order == list(refs[:2])
    for ref in refs[1:]:
        gates[ref].set()
    await agent.clock.drain(128)
    assert not transcribe_order and fetch_order == list(refs[:2])
    gates["first"].set()
    for i, ref in enumerate(refs):
        await agent.clock.drain(128)
        assert transcribe_order == list(refs[: i + 1])
        decode[ref].set()
    await task
    assert [media(agent, incoming, i)["transcript"] for i in range(4)] == list(refs)
    await finish(agent)


async def test_voice_transcript_retention_no_audio_assets_or_private_audit(tmp_path, monkeypatch):
    from clytie.agent.catch_up import HeldConversation

    agent, channel, _ = await make_voice(tmp_path)
    audio = pcm(1)
    words = "fictional transcript " * 100

    async def fetch(part, cancel, *, max_bytes):
        assert part.raw_ref == "fictional-audio"
        return MediaContent(data=audio, media_type="audio/wav")

    async def transcribe(*args):
        return Transcript(text=words)

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    incoming = voice(agent)
    held = HeldConversation(agent, private=True)
    await agent.receive(incoming, holding=held, historical=True)
    assert len(held.history) == 1
    row = media(agent, incoming)
    assert row["transcript"] == words[:1000] and row["asset_id"] is None and row["duration_s"] == 1
    stored = agent.ledger.get("inbound", incoming.event_id)
    assert stored["historical"] and stored["message"]["parts"][0]["raw_ref"] is None
    evidence = repr((agent.ledger.rows("audit"), agent.log.entries, agent.host.log.entries))
    assert "fictional transcript" not in evidence and "fictional-audio" not in evidence
    assert "audio.transcribed" in evidence
    assert all(
        audio not in path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and path.name != ".lock"
    )
    agent.clock.advance(24 * 3600)
    agent.ledger.expire_content(1)
    assert not media(agent, incoming)
    assert agent.ledger.get("inbound", incoming.event_id)["message"]["parts"] is None
    assert not agent.ledger.update_media(incoming.event_id, 0, "ok", transcript="fictional late")
    held.history[0][1].release()
    await finish(agent)


@pytest.mark.parametrize("disabled", ["platform", "transcriber"])
async def test_unsupported_or_unconfigured_audio_keeps_plain_placeholder(
    tmp_path, monkeypatch, disabled
):
    from clytie.agent.policy import text_parts

    if disabled == "platform":
        agent, channel, model = await make_voice(tmp_path)
    else:
        agent, channel, model = await make_agent(tmp_path)
        features = channel.features().model_copy(update={"supports_audio_fetch": True})
        monkeypatch.setattr(channel, "features", lambda: features)
    calls = []

    async def fetch(*args, **kwargs):
        calls.append(True)
        raise AssertionError

    monkeypatch.setattr(channel, "fetch_media", fetch, raising=False)
    incoming = voice(agent)
    await agent.receive(incoming)
    await agent.drain()
    assert not calls and media(agent, incoming) is None
    assert "[语音]" in "\n".join(text_parts(m.parts) for m in model.requests[-1].messages)
    await finish(agent)


async def test_voice_shutdown_releases_waiters_without_new_attention(tmp_path, monkeypatch):
    agent, channel, model = await make_voice(tmp_path)
    started = asyncio.Event()

    async def fetch(part, cancel, *, max_bytes):
        started.set()
        await cancel.wait()
        cancel.raise_if_cancelled()

    async def transcribe(*args):
        raise AssertionError

    setup_audio(agent, channel, monkeypatch, fetch, transcribe)
    incoming = voice(agent, ("one", "two", "three"))
    task = asyncio.create_task(agent.receive(incoming))
    await started.wait()
    agent.shutting_down = True
    agent.voice.stop()
    await task
    await agent.drain()
    assert not model.requests
    assert [media(agent, incoming, i)["status"] for i in range(3)] == ["failed"] * 3
    assert agent.ledger.get("inbound", incoming.event_id)["reason"] == "shutting_down"
    await finish(agent)


async def test_same_ordered_voice_hints_in_private_and_group(tmp_path, monkeypatch):
    agent, channel, _ = await make_agent(
        tmp_path,
        changes={
            "names": {
                "internal": " 云杉 ",
                "external": {"public_group": "EchoFern", "owner_private": "琥珀"},
            },
            "audio": {
                "transcriber": "fictional-transcriber",
                "hints": ["ECHOFERN", "  星屿 ", "云杉", " "],
            },
        },
    )
    seen = []

    async def fetch(part, cancel, *, max_bytes):
        return MediaContent(data=pcm(1), media_type="audio/wav")

    async def recognize(audio, language, maximum, cancel, hints):
        seen.append(list(hints))
        return Transcript(text="fictional")

    setup_audio(agent, channel, monkeypatch, fetch, recognize)
    behavior = agent.host.behavior

    async def skip_reply(cid, phase, arg, **kwargs):
        if phase == "attention":
            return Skip()
        return await behavior(cid, phase, arg, **kwargs)

    monkeypatch.setattr(agent.host, "behavior", skip_reply)
    try:
        for scene, role in [("owner_private", "owner"), ("public_group", "member")]:
            await agent.receive(voice(agent, scene=scene, role=role))
            await agent.drain()
        assert seen == [["云杉", "EchoFern", "琥珀", "星屿"]] * 2
    finally:
        await finish(agent)
