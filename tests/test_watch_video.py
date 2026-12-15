"""B25a offline acceptance. No actual media or provider."""

import asyncio
import stat
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest

from clytie.agent.policy import text_parts
from clytie.agent.video import WATCH, VideoService
from clytie.kernel.task_card import render_task_card
from clytie.sdk import MediaTooLarge, PluginUnavailable, VideoInfo, VideoReading
from clytie.sdk.types import MediaContent, VideoPart

from .test_agent import event, finish, make_agent
from .test_agent_materials import context_text, tool_round
from .test_task_ack import ack_audit, declare_heavy_echo, tool_turn

PID = "fictional-video"
TURN = {
    **tool_round(WATCH.name, {"number": 1, "question": "fictional-question"}),
    "text": "先看看。",
}
BODY = "fictional-description" * 12


def video(agent, duration=80, **kwargs):
    e = event(agent, **kwargs)
    return e.model_copy(
        update={
            "message": e.message.model_copy(
                update={
                    "parts": [
                        *e.message.parts,
                        VideoPart(raw_ref="fictional-reference", duration_s=duration),
                    ]
                }
            )
        }
    )


def audits(a):
    return [r for r in a.ledger.rows("audit") if r["kind"] == "video.watch"]


async def setup(tmp_path, *turns, duration=80, deadline=600, visible=True, **config):
    a, c, m = await make_agent(
        tmp_path,
        *(turns or [TURN]),
        changes={
            "video": {"reader": PID, **config},
            "tasks": {"default_deadline_seconds": deadline},
            "task_reactions": {"enabled": visible, "min_interval_seconds": 0},
        },
    )
    state = SimpleNamespace(
        taken=0, reads=[], entered=asyncio.Event(), gate=None, error=None, enabled=True
    )
    features = c.features()
    c.features = lambda: features.model_copy(update={"supports_video_fetch": True})

    async def fetch(part, cancel, *, max_bytes):
        state.taken += 1
        assert max_bytes == 200 * 1024**2
        if state.error == "unsupported":
            raise ValueError("unsupported")
        if state.error == "fetch_failed":
            raise ValueError("fictional-reference")
        if state.error == "too_large":
            raise MediaTooLarge()
        return MediaContent(data=b"fictional", media_type="video/mp4")

    c.fetch_media = fetch
    a.host.allows_video = lambda cid, pid: state.enabled and pid == PID
    original = a.host.invoke

    async def invoke(cid, pid, point, key, *args, **options):
        if pid != PID:
            return await original(cid, pid, point, key, *args, **options)
        assert point == key == "video_reader"
        file, token, *rest = args
        root = a.host.home / "run" / "tmp" / "video" / cid
        if file.path.parent.suffix == ".download":
            assert file.path.parent.parent == root
        else:
            assert file.path.parent == root
        assert (
            file.path.read_bytes() == b"fictional" and not file.path.stat().st_mode & stat.S_IWUSR
        )
        if options["method"] == "probe":
            if state.error == "unreadable":
                raise ValueError("unreadable")
            return VideoInfo(duration_s=duration)
        state.reads.append(rest)
        state.entered.set()
        if state.gate:
            await state.gate.wait()
        if state.error == "reader_unavailable":
            raise PluginUnavailable("unavailable")
        if state.error == "model_error":
            raise ValueError("model_error")
        return VideoReading(
            text=BODY, watched_s=rest[1], rounds=3, frames=6, usage={"input_tokens": 31}
        )

    a.host.invoke = invoke
    return a, c, m, state


@pytest.mark.parametrize(
    "duration,options,status,watched",
    [
        (6, {}, "ok", 6),
        (80, {"max_seconds": 30}, "partial", 30),
        (80, {"daily_minutes": 1}, "partial", 60),
        (80, {"daily_minutes": 0}, "daily_limit", 0),
    ],
)
async def test_watch_limits_audit_and_short_video(tmp_path, duration, options, status, watched):
    a, c, m, s = await setup(tmp_path, duration=duration, **options)
    trace = await a.receive(video(a, duration))
    await a.drain()
    assert len(m.requests) == 2
    assert WATCH in m.requests[0].tools
    [row] = audits(a)
    assert row["status"] == status and row["watched_s"] == watched
    assert s.taken == int(watched > 0)
    assert row["trace_id"] == trace and row["plugin"] == PID and row["role"] == "owner"
    assert row["conversation_kind"] == "private" and row["elapsed_s"] >= 0
    assert (
        "fictional-reference" not in str(row)
        and "fictional-question" not in str(row)
        and BODY not in str(row)
    )
    if watched:
        assert row["duration_s"] == duration and row["frames"] == 6 and row["rounds"] == 3
        assert row["usage"]["input_tokens"] == 31
        assert s.reads == [["fictional-question", watched]]
        assert BODY in context_text(m.requests[-1])
        assert ("只看了前" in context_text(m.requests[-1])) == (status == "partial")
    else:
        assert "今天看视频的额度用完了" in context_text(m.requests[0])
    assert not list(a.video.folder.glob("*.video"))
    await finish(a)


@pytest.mark.parametrize(
    "code",
    ["unsupported", "fetch_failed", "too_large", "unreadable", "reader_unavailable", "model_error"],
)
async def test_watch_failures_not_charged(tmp_path, code):
    a, c, m, s = await setup(tmp_path, daily_count=1)
    s.error = code
    await a.receive(video(a))
    await a.drain()
    assert audits(a)[0]["status"] == code
    if code == "fetch_failed":
        text = context_text(m.requests[-1])
        assert "视频取不到了，可能已经过期" in text
        assert "这个链接里的视频没能下载下来" not in text
    assert a.video.remaining() == 7200
    assert not list(a.video.folder.glob("*.video"))
    assert code not in context_text(m.requests[-1]) and "fictional-reference" not in context_text(
        m.requests[-1]
    )
    await finish(a)


@pytest.mark.parametrize(
    "deadline,advance,status",
    [(80, 0, "timeout"), (300, 240, "timeout"), (300, 301, "timeout"), (300, None, "cancelled")],
)
async def test_deadline_reserve_cancel_cleanup(tmp_path, deadline, advance, status):
    a, c, m, s = await setup(tmp_path, deadline=deadline)
    s.gate = asyncio.Event()
    trace = await a.receive(video(a))
    if advance != 0:
        await s.entered.wait()
        assert len(list(a.video.folder.iterdir())) == 1
        if advance is None:
            a.kernel.tokens[trace].cancel("cancelled")
        else:
            a.clock.advance(advance)
    await a.drain()
    assert audits(a)[0]["status"] == status
    assert not list(a.video.folder.glob("*.video"))
    if advance == 0:
        assert s.taken == 0
    if advance in (0, 240):
        assert len(m.requests) == 2 and "视频太长，没看完" in context_text(m.requests[-1])
        assert c.sent and audits(a)[0]["elapsed_s"] == advance
    if advance == 301:
        assert len(m.requests) == 1
        assert a.ledger.get("record", trace)["exec_status"] != "ok"
    await finish(a)


async def test_wait_counts_and_serializes(tmp_path):
    a, c, m, s = await setup(tmp_path, TURN, TURN, timeout_s=60)
    s.gate = asyncio.Event()
    first = await a.receive(video(a))
    await s.entered.wait()
    a.clock.advance(10)
    second = await a.receive(video(a))
    await a.clock.drain(500)
    assert s.taken == 1 and a.ledger.health_counts()["tasks"]["running"] == 2
    a.clock.advance(40)
    s.gate.set()
    await a.drain()
    assert s.taken == 1
    assert [(r["trace_id"], r["status"]) for r in audits(a)] == [(first, "ok"), (second, "timeout")]
    await finish(a)


@pytest.mark.parametrize(
    "minutes,statuses",
    [(120, ["ok"]), (120, ["ok", "ok"]), (0, ["daily_limit"])],
    ids=["single", "repeated", "daily-limit"],
)
async def test_video_only_omits_task_card_but_keeps_reactions(tmp_path, minutes, statuses):
    turns = []
    for index in range(len(statuses)):
        turn = tool_round(WATCH.name, {"number": 1, "question": f"fictional-question-{index}"})
        turn["tool_calls"][0]["call_id"] = f"watch-{index}"
        turns.append(turn)
    final = {"finish": "stop", "text": "fictional result"}
    a, c, _, _ = await setup(tmp_path, *turns, final, daily_minutes=minutes)
    try:
        trace = await a.receive(video(a))
        await a.drain()
        assert a.ledger.get("record", trace)["task_id"]
        assert [r["status"] for r in audits(a)] == statuses
        assert [text_parts(i.parts) for i in c.sent] == [final["text"]]
        assert any(i.trace_id == trace for i in c.reacts)
    finally:
        await finish(a)


@pytest.mark.parametrize(
    "turns",
    [(TURN, tool_turn()), (tool_turn(), TURN), (tool_turn(),)],
    ids=["video-first", "plugin-first", "plugin-only"],
)
async def test_heavy_plugin_keeps_task_card_with_or_without_video(tmp_path, turns):
    final = {"finish": "stop", "text": "fictional result"}
    a, c, _, _ = await setup(tmp_path, *turns, final)
    declare_heavy_echo(a)
    try:
        trace = await a.receive(video(a) if TURN in turns else event(a))
        await a.drain()
        calls = [r["tool"] for r in a.ledger.rows("invocation") if r["trace_id"] == trace]
        assert calls == [t["tool_calls"][0]["tool"] for t in turns]
        task_id = a.ledger.get("record", trace)["task_id"]
        card = render_task_card(a.config, task_id, 0, scene="owner_private")
        [reply] = c.sent
        assert [p.text for p in reply.parts] == [final["text"], "\n" + card]
    finally:
        await finish(a)


@pytest.mark.parametrize("visible", [False, True])
async def test_video_task_feedback_and_chat(tmp_path, visible):
    a, c, m, s = await setup(tmp_path, visible=visible)
    s.gate = asyncio.Event()
    trace = await a.receive(video(a))
    await s.entered.wait()
    assert a.ledger.health_counts()["tasks"]["running"] == 1
    ordinary = await a.receive(video(a, text="fictional-midway"))
    await a.clock.drain(500)
    assert c.sent[-1].trace_id == ordinary
    assert bool(c.reacts) == visible
    assert ack_audit(a, trace) == ([] if visible else ["sent"])
    s.gate.set()
    await a.drain()
    assert "fictional-midway" in context_text(m.requests[-1])
    assert "视频 #2" in context_text(m.requests[-1])
    assert c.sent[-1].trace_id == trace
    await finish(a)


@pytest.mark.parametrize("limit", ["seconds", "count"])
async def test_remaining_eight_seconds_or_count_resets_at_midnight(tmp_path, limit):
    a, c, m, s = await setup(
        tmp_path,
        TURN,
        {"text": "done", "finish": "stop"},
        TURN,
        {"text": "done", "finish": "stop"},
        TURN,
        duration=52,
        daily_minutes=1 if limit == "seconds" else 2,
        daily_count=1 if limit == "count" else 2,
    )
    a.clock.local_tz = timezone(timedelta(hours=8))
    for i in range(3):
        if i == 2:
            a.clock.advance(16 * 60 * 60)  # Local midnight, still the same UTC day.
        await a.receive(video(a))
        await a.drain()
    assert [r["status"] for r in audits(a)] == ["ok", "daily_limit", "ok"]
    assert s.taken == 2
    await finish(a)


async def test_video_material_and_prompt_prefix(tmp_path):
    a, c, m, s = await setup(tmp_path)
    e = video(a)
    await a.receive(e)
    await a.drain()
    await a.receive(event(a, reply_to=e.message.ref))
    await a.drain()
    first, _, second = m.requests
    assert context_text(second).count("[视频 #1：1分20秒，可用 core_watch_video 观看]") == 2
    assert [x.parts for x in first.messages[:2]] == [x.parts for x in second.messages[:2]]
    assert first.messages[1].cache_breakpoint
    assert (
        "[资料1] 视频 #1（" in context_text(second)
        and "发的，1分20秒，" in context_text(second)
        and BODY in context_text(second)
    )
    a.clock.advance(1000)
    m.turns.append(tool_round("core_recall_material", {"number": 1}))
    await a.receive(event(a))
    await a.drain()
    assert BODY not in context_text(m.requests[-2]) and BODY in context_text(m.requests[-1])
    a.config["context"] = {"max_messages": 1}
    await a.receive(event(a))
    await a.drain()
    assert "[资料1] 视频（" in context_text(m.requests[-1])
    assert WATCH in m.requests[-1].tools and WATCH.name not in m.requests[-1].callable_tools
    a.clock.advance(24 * 60 * 60)
    await a.receive(event(a))
    await a.drain()
    assert "[资料1]" not in context_text(m.requests[-1])
    await finish(a)


async def test_video_scope_and_recheck(tmp_path):
    a, c, m, s = await setup(tmp_path)
    for scene, roles in [
        ("owner_private", {"owner"}),
        ("public_group", {"owner", "member", "stranger"}),
    ]:
        for role in ("owner", "member", "stranger", "peer"):
            e = video(a, scene=scene, role=role)
            assert a.video.available(e.message.sender, e.conversation) == (role in roles)
    a.config["tool_scopes"] = {
        WATCH.name: {"private": ["member"], "group": ["peer"], "exclude": ["excluded"]}
    }
    for role in ["peer", "member"]:
        e = video(a, scene="public_group", role=role)
        assert a.video.available(e.message.sender, e.conversation) == (role == "peer")
    e = video(a, scene="public_group", role="peer", actor="excluded")
    assert not a.video.available(e.message.sender, e.conversation)
    await a.receive(video(a))
    await a.drain()
    assert (
        s.taken == 0
        and WATCH in m.requests[0].tools
        and WATCH.name not in m.requests[0].callable_tools
    )
    assert WATCH.name not in context_text(m.requests[0])
    a.config.pop("tool_scopes")

    async def changed(req, cancel):
        assert WATCH in req.tools
        a.config["tool_scopes"] = {WATCH.name: {"private": []}}
        from clytie.sdk.types import ModelTurn

        return ModelTurn(usage={}, **TURN)

    m.turns.append(changed)
    await a.receive(video(a))
    await a.drain()
    assert s.taken == 0 and not audits(a)
    assert len(m.requests) == 4
    await finish(a)


async def test_disabled_unavailable_and_out_of_window(tmp_path):
    a, c, m, s = await setup(tmp_path, tool_round(WATCH.name, {"number": 2}))
    await a.receive(video(a, None))
    await a.drain()
    assert "视频编号无效" in context_text(m.requests[-1]) and not s.taken
    assert "[视频 #1，可用 core_watch_video 观看]" in context_text(m.requests[0])
    s.enabled = False
    await a.receive(video(a))
    await a.drain()
    assert "[视频]" in context_text(m.requests[-1]) and WATCH not in m.requests[-1].tools
    folder = a.host.home / "run" / "tmp" / "video" / a.cid
    folder.mkdir(parents=True, exist_ok=True)
    stale = folder / ("a" * 32 + ".video")
    stale.write_bytes(b"fictional")
    keep = folder / "other"
    keep.write_bytes(b"keep")
    old = a.host.home / "tmp" / "video" / a.cid / stale.name
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"fictional")
    VideoService(a)
    assert not stale.exists() and keep.exists()
    assert old.read_bytes() == b"fictional"
    await finish(a)


async def test_forward_unavailable_proactive_and_protection(tmp_path):
    from clytie.sdk.types import ForwardPart

    a, c, m, s = await setup(tmp_path, {"finish": "stop", "text": "done"})
    original = event(a)
    forward = ForwardPart(
        status="ok", total=1, messages=[{"parts": [VideoPart(raw_ref="forwarded")]}]
    )
    await a.receive(
        original.model_copy(
            update={"message": original.message.model_copy(update={"parts": [forward]})}
        )
    )
    await a.drain()
    assert "[视频]" in context_text(m.requests[-1]) and WATCH in m.requests[-1].tools
    assert WATCH.name not in m.requests[-1].callable_tools
    await a.receive(video(a))
    await a.drain()
    assert WATCH in m.requests[-1].tools
    await a.submit("owner_private", topic="fictional", reason="contract", tools=True)
    await a.drain()
    assert WATCH in m.requests[-1].tools and WATCH.name not in m.requests[-1].callable_tools
    a.protection.active = True
    for role in ("member", "owner"):
        e = event(a, scene="public_group", role=role)
        assert a.video.available(e.message.sender, e.conversation) == (role == "owner")
    await finish(a)
