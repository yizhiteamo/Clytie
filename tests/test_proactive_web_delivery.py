"""Exercise the pause switch while proactive images await delivery."""

import asyncio

import pytest

from clytie.agent.web_sharing import Selection
from clytie.kernel.delivery import OwnedFinalization
from clytie.sdk.types import Receipt

from .test_agent import finish
from .test_web_sharing import choose, photos, read_page, run, setup


@pytest.mark.parametrize(
    "case", ["normal", "early", "last", "retry", "second", "started", "unknown", "resume"]
)
async def test_proactive_pause_at_web_delivery(tmp_path, monkeypatch, case):
    a, c, m = await setup(
        tmp_path,
        monkeypatch,
        read_page(),
        choose(1, 2) if case == "second" else choose(1),
        formats=("GIF", False),
        proactive={"tools": {"read_url": {"daily": 4}}},
    )
    try:
        features = c.features().model_copy(update={"max_images_per_message": 1})
        c.features = lambda: features
        a.kernel.delivery.backoff = [0]
        grants = []
        calls = []
        checked = []
        send = c.send
        read = OwnedFinalization.read
        grant = Selection.grant
        allow = Selection.allow_send
        reader = a.host.asset_store.bind(a.cid, "fake-channel")

        async def pause():
            assert (await a.proactive_pause.set(True))["paused"]
            assert (await a.proactive_pause.status())["paused"]

        async def before(selection, intent, owner):
            if case == "early":
                await pause()
            return await allow(selection, intent, owner)

        async def delayed(owner, fn, *args, **kwargs):
            result = await read(owner, fn, *args, **kwargs)
            if getattr(fn, "__func__", None) is Selection.delivery_state:
                checked.append(bool(result[1]))
                if (case in ("last", "resume") and len(checked) == 1) or (
                    case in ("retry", "second") and len(checked) == 2
                ):
                    await pause()
            return result

        def capture(selection, intent, token):
            grants.append(intent.intent_id)
            return grant(selection, intent, token)

        async def platform(intent, token):
            if intent.parts[0].type == "image":
                calls.append(intent.intent_id)
                assert await reader.read(intent.parts[0].asset.asset_id)
                if case == "retry" and len(calls) == 1:
                    return Receipt(
                        intent_id=intent.intent_id,
                        status="failed",
                        error={"code": "transient", "message": ""},
                        at=a.clock.now(),
                    )
                if case in ("started", "unknown"):
                    await pause()
                if case == "unknown":
                    return Receipt(intent_id=intent.intent_id, status="unknown", at=a.clock.now())
            return await send(intent, token)

        monkeypatch.setattr(Selection, "allow_send", before)
        monkeypatch.setattr(OwnedFinalization, "read", delayed)
        monkeypatch.setattr(Selection, "grant", capture)
        c.send = platform

        async def submit():
            proposal = await a.submit(
                "owner_private", topic="fixture", reason="fixture", tools=True
            )
            await a.drain()
            return proposal.trace_id

        trace = await submit()
        rows = [i for i in a.ledger.intents(trace) if i.get("web_image_sources")]
        assert checked == [True] * ({"early": 0, "retry": 2, "second": 2}.get(case, 1))
        assert grants == calls and len(calls) == int(case not in ("early", "last", "resume"))
        expected = {
            "normal": ["sent"],
            "second": ["sent", "failed"],
            "started": ["sent"],
            "unknown": ["unknown"],
        }.get(case, ["failed"])
        assert [i["status"] for i in rows] == expected
        assert len(photos(c)) == expected.count("sent")
        attempts = [
            i["receipt"]["status"]
            for i in a.ledger.rows("attempt")
            if i["intent_id"] in {r["intent_id"] for r in rows}
        ]
        assert attempts == (["failed", "failed"] if case == "retry" else expected)
        if case == "resume":

            async def select(req, cancel):
                from clytie.sdk.types import ModelTurn

                return ModelTurn(usage={}, **choose(req.reply_image_candidates[0].number))

            m.turns.extend([read_page(4), select, read_page(6), select])
            await run(a)
            assert len(photos(c)) == 1
            assert (await a.proactive_pause.status())["paused"]
            assert not (await a.proactive_pause.set(False))["paused"]
            second = await submit()
            assert len(photos(c)) == 2 and c.sent[-1].trace_id == second
            assert grants == calls and len(calls) == 2
            assert rows == a.ledger.intents(trace)
    finally:
        await finish(a)


async def test_pause_write_invalidates_inflight_status_and_serializes_resume(tmp_path, monkeypatch):
    from clytie.agent import proactive_pause
    from clytie.sdk.testing import MockClock

    (tmp_path / "companions" / "companion_a" / "state").mkdir(parents=True)
    switch = proactive_pause.ProactivePause(tmp_path, "companion_a", MockClock())
    previous = await switch.unpaused_revision()
    assert switch.still_unpaused(previous)
    read, read_release = asyncio.Event(), asyncio.Event()
    written, publish = asyncio.Event(), asyncio.Event()
    original = switch.status
    finish_write = proactive_pause.finish_cleanup

    async def old_status():
        result = await original()
        read.set()
        await read_release.wait()
        return result

    async def delay(operation):
        result = await finish_write(operation)
        written.set()
        await publish.wait()
        return result

    monkeypatch.setattr(switch, "status", old_status)
    monkeypatch.setattr(proactive_pause, "finish_cleanup", delay)
    pending = asyncio.create_task(switch.unpaused_revision())
    await read.wait()
    pause = asyncio.create_task(switch.set(True))
    try:
        await written.wait()
        assert (await original())["paused"]
        assert not switch.still_unpaused(previous)
        resuming = asyncio.Event()

        async def enable():
            resuming.set()
            return await switch.set(False)

        resume = asyncio.create_task(enable())
        await resuming.wait()
        assert not resume.done()
        publish.set()
        assert (await pause)["paused"]
        assert not (await resume)["paused"]
    finally:
        publish.set()
        read_release.set()
    assert await pending is None
    assert not switch.still_unpaused(previous)
    assert switch.still_unpaused(await switch.unpaused_revision())

    def fail(*args, **kwargs):
        raise OSError("fixture")

    monkeypatch.setattr(proactive_pause, "atomic_write", fail)
    with pytest.raises(OSError, match="fixture"):
        await switch.set(True)
    assert not (await original())["paused"]
    assert switch.still_unpaused(await switch.unpaused_revision())
