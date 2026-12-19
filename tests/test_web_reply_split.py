"""Independence of started text splits and subsequent web attachment attempts."""

import asyncio

import pytest

from clytie.agent.web_sharing import Selection
from clytie.kernel.delivery import OwnedFinalization
from clytie.sdk.types import ModelTurn, Receipt, TextPart

from .test_agent import event, finish
from .test_agent_materials import tool_round
from .test_web_image_revocation import LiveSource, web_number
from .test_web_sharing import choose, photos, read_page, run, setup


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "before",
        "queued_cancel",
        "queued_deadline",
        "queued_source",
        "committed_cancel",
        "committed_deadline",
        "plain_committed_cancel",
        "plain_committed_deadline",
        "revoke",
        "sending",
        "confirmed",
        "plain",
        "same",
        "deadline",
        "source",
        "unknown",
        "permanent",
        "group_timeout",
        "shutdown",
        "admission",
        "retry",
    ],
)
async def test_web_reply_split_delivery(tmp_path, monkeypatch, case):
    a, c, m = await setup(tmp_path, monkeypatch, tasks={"default_deadline_seconds": 10})
    delivery = a.kernel.delivery
    delivery.backoff = [0]
    send, behavior = c.send, a.host.behavior
    single, grant = delivery._send_one, Selection.grant
    reached, resume = asyncio.Event(), asyncio.Event()
    calls, grants = [], []
    source = None
    cancelling = None
    plain = case.startswith("plain")
    queued = case.startswith("queued_")
    committed = "committed_" in case
    snapshots = []
    persist = OwnedFinalization.persist

    async def split(cid, phase, value, **kwargs):
        if phase == "after_generation" and value.parts and value.parts[0].text == "one two":
            return value.model_copy(
                update={"form": "split", "parts": [TextPart(text=t) for t in ("one", "two")]}
            )
        return await behavior(cid, phase, value, **kwargs)

    async def view(req, token):
        number = web_number(req)
        return ModelTurn(usage={}, **tool_round("core_view_image", {"numbers": [number]}))

    async def pick(req, token):
        return ModelTurn(usage={}, **choose(req.reply_image_candidates[0].number, text="one two"))

    async def pause():
        reached.set()
        await resume.wait()

    async def boundary(owner, fn, *args, **kwargs):
        if (queued or committed) and fn == delivery._begin_attempt and not snapshots:
            row = a.ledger.get("intent", args[0])
            if row.get("split") and row["split"]["index"] == 0:
                if committed:
                    result = await persist(owner, fn, *args, **kwargs)
                    row = a.ledger.get("intent", args[0])
                snapshots.append(
                    (delivery.group_started(row), row["status"], row["attempts"], list(calls))
                )
                await pause()
                if committed:
                    return result
        return await persist(owner, fn, *args, **kwargs)

    async def one(key, *args, **kwargs):
        row = a.ledger.get("intent", key)
        if row.get("split"):
            index = row["split"]["index"]
            if (
                index == 0
                and case in ("before", "revoke")
                or index == 1
                and case
                in ("confirmed", "source", "deadline", "shutdown", "admission", "group_timeout")
            ):
                await pause()
        return await single(key, *args, **kwargs)

    def capture(selection, intent, token):
        grants.append(intent.intent_id)
        return grant(selection, intent, token)

    async def platform(intent, token):
        calls.append(intent.split.index if intent.split else intent.parts[0].type)
        if intent.split and len(calls) == 1:
            if case in ("sending", "plain", "same", "unknown", "permanent", "retry"):
                await pause()
            if case == "unknown":
                return Receipt(intent_id=intent.intent_id, status="unknown", at=a.clock.now())
            if case in ("permanent", "retry"):
                return Receipt(
                    intent_id=intent.intent_id,
                    status="failed",
                    at=a.clock.now(),
                    error={
                        "code": "transient" if case == "retry" else "invalid_request",
                        "message": "",
                    },
                )
        return await send(intent, token)

    try:
        if plain:
            incoming = event(a)
            if case.endswith("deadline"):
                m.turns.append(read_page(3, image_task=True))
            m.turns.append(choose(text="one two"))
        elif case == "same" or case.endswith("deadline"):
            incoming = event(a)
            m.turns.extend([read_page(3, image_task=True), pick])
        else:
            if case in ("source", "queued_source"):
                source = LiveSource(a, m)
                await source.start(monkeypatch, read_page(3, image_task=True))
                first = source.first
            else:
                m.turns.extend([read_page(3), choose(text="fixture")])
                first = await run(a)
            incoming = event(a, reply_to=first.message.ref)
            m.turns.extend([view, pick])
        monkeypatch.setattr(OwnedFinalization, "persist", boundary)
        monkeypatch.setattr(Selection, "grant", capture)
        delivery._send_one, a.host.behavior, c.send = one, split, platform
        trace = await a.receive(incoming)
        worker = a.kernel.queued[trace]
        if case != "normal":
            waiter = asyncio.create_task(reached.wait())
            try:
                await asyncio.wait({waiter, worker}, return_when=asyncio.FIRST_COMPLETED)
                assert reached.is_set(), calls
            finally:
                waiter.cancel()
            if case in ("source", "queued_source"):
                await source.cancel()
            elif case == "revoke":
                a.config["web_image_sharing"] = {}
            elif case.endswith("deadline"):
                a.clock.advance(10)
            else:
                cancelling = asyncio.create_task(
                    a.kernel.cancel(
                        a.cid,
                        incoming.message.sender,
                        "owner_private",
                        reply_to=incoming.message.ref,
                    )
                )
                await a.kernel.tokens[trace].wait()
                assert a.ledger.get("record", trace)["cancelled"]
                if case == "group_timeout":
                    a.clock.advance(delivery.group_max)
                if case == "shutdown":
                    delivery.session_ending = True
                if case == "admission":
                    a.admission.conversations.pop("owner_private")
            resume.set()
        await worker
        if cancelling:
            assert await cancelling == "cancelled"
        rows = [r for r in a.ledger.intents(trace) if not r["status_reaction"]]
        texts = [r for r in rows if r.get("split")]
        pictures = [r for r in rows if r.get("web_image_sources")]
        if queued or committed:
            state, count = ("sending", 1) if committed else ("pending", 0)
            assert snapshots == [(committed, state, count, [])]
            assert all(
                t["attempts"] == count and delivery.group_started(t) == committed for t in texts
            )
            attempts = [
                r
                for r in a.ledger.rows("attempt")
                if r["intent_id"] in {t["intent_id"] for t in texts}
            ]
            assert [r["receipt"]["status"] for r in attempts] == (
                ["sent", "sent"] if committed else []
            )
        assert len(texts) == 2 and len(rows) == 2 + len(pictures)
        assert len(grants) == len(photos(c)) == int(case == "normal")
        assert [r["status"] for r in pictures] == (
            [] if plain else ["sent" if case == "normal" else "failed"]
        )
        blocked = {
            "before": "cancelled_before_send",
            "queued_cancel": "cancelled_before_send",
            "queued_deadline": "cancelled_before_send",
            "revoke": "skipped_after_failure",
            "queued_source": "skipped_after_failure",
            "unknown": "skipped_after_unknown",
            "permanent": "skipped_after_failure",
            "group_timeout": "group_timeout",
            "shutdown": "shutdown_before_send",
            "admission": "not_admitted",
        }
        if case in blocked:
            assert calls == ([] if queued or case in ("before", "revoke") else [0])
            assert texts[1]["error"]["code"] == blocked[case]
            assert texts[0]["status"] == {
                "before": "failed",
                "queued_cancel": "failed",
                "queued_deadline": "failed",
                "revoke": "failed",
                "queued_source": "failed",
                "unknown": "unknown",
                "permanent": "failed",
            }.get(case, "sent")
        else:
            assert calls == ({"normal": [0, 1, "image"], "retry": [0, 0, 1]}.get(case, [0, 1])), (
                texts[1]["error"]
            )
            assert [r["status"] for r in texts] == ["sent", "sent"]
        if (cancelling or case.endswith("deadline")) and pictures:
            assert pictures[0]["error"]["code"] == "cancelled_before_send"
        if case in ("source", "queued_source"):
            assert not a.ledger.get("record", trace)["cancelled"]
    finally:
        resume.set()
        if source:
            await source.close()
        else:
            await finish(a)
