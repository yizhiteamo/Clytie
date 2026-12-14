"""SDK and agent side of retained conversation boundaries. Fictional events only."""

import json

import pytest
from pydantic import ValidationError

from clytie.agent.judgment import AttentionJudgments
from clytie.agent.model_session import ChatSessions
from clytie.agent.policy import text_parts
from clytie.memory.presence import bind_presence
from clytie.sdk import CancelToken, ModelSession
from clytie.sdk.testing import MockClock
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import ConversationNotice, ModelRequest, QuotaSnapshot, RecollectItem

from .test_agent import event, finish, make_agent
from .test_agent_judgment import ANSWER, FACTS, group
from .test_agent_materials import tool_round
from .test_memory_agent import write
from .test_memory_recollection import commit
from .test_prompt_prefix import ordinary, prefix_content


def test_session_contract():
    req = sample_request(MockClock())
    assert req.session is None
    data = req.model_dump()
    session = ModelSession(key="scope", epoch="version", head_count=0, stable_count=1)
    request = ModelRequest.model_validate({**data, "session": session})
    assert ModelRequest.model_validate_json(request.model_dump_json()).session == session
    for bad in [
        dict(key=""),
        dict(epoch=""),
        dict(head_count=2),
        dict(stable_count=-1),
        dict(stable_count=True),
        dict(stable_count=len(req.messages) + 1),
    ]:
        with pytest.raises(ValidationError):
            ModelRequest.model_validate({**data, "session": {**session.model_dump(), **bad}})


async def test_session_chat_and_proactive(tmp_path):
    agent, _, model = await make_agent(tmp_path, tool_round("echo", {"text": "fixture"}))
    try:
        await ordinary(agent, event(agent, "private sample"))
        await ordinary(agent, group(agent, "group sample", mention=True))
        await agent.submit("owner_private", topic="fictional", reason="test")
        await agent.drain()
        first, second, public, proactive = model.requests
        assert first.session == second.session
        assert len({first.session.key, public.session.key, proactive.session.key}) == 3
        for req in model.requests:
            session = req.session
            assert session.head_count == 1 and req.messages[0].role == "system"
            assert req.messages[session.stable_count].role == "system"
            assert "test_group" not in session.key and "owner_private" not in session.key
    finally:
        await finish(agent)


async def test_no_judgment_session(tmp_path):
    agent, _, model = await make_agent(tmp_path, {"text": json.dumps(ANSWER), "finish": "stop"})
    try:
        item = group(agent, "sample")
        await AttentionJudgments(agent).decide(item.conversation, [item], FACTS)
        assert model.requests and model.requests[0].session is None
    finally:
        await finish(agent)


async def test_stable_before_continuation(tmp_path):
    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_single_message_chars": 100}}
    )
    try:
        await ordinary(agent, event(agent, "x" * 150 + "end-fixture"))
        await ordinary(agent, event(agent, "next"))
        first, second = model.requests
        cut = first.session.stable_count
        assert cut == 2
        assert "end-fixture" in text_parts(first.messages[cut].parts)
        assert "续文" in text_parts(first.messages[cut].parts)
        assert "end-fixture" not in str(second.messages)
        assert prefix_content(first.messages[:cut]) == prefix_content(second.messages[:cut])
        assert first.session.epoch == second.session.epoch
    finally:
        await finish(agent)


async def test_local_epochs_and_expiration(tmp_path):
    agent, _, model = await make_agent(tmp_path)

    async def read():
        await ordinary(agent, event(agent))
        await ordinary(agent, group(agent, "fixture", mention=True))
        return [req.session.epoch for req in model.requests[-2:]]

    try:
        last = await read()
        assert last == await read()
        for kind, actor in [
            ("recall", "member"),
            ("recall", "companion_a"),
            ("member_leave", "member"),
            ("member_join", "member"),
            ("member_leave", "owner"),
            ("member_join", "owner"),
        ]:
            msg = group(agent, "fixture")
            notice = ConversationNotice(kind=kind, actor_id=actor, target=msg.message.ref)
            await agent.receive(
                msg.model_copy(update=dict(type="conversation.notice", message=None, notice=notice))
            )
            current = await read()
            assert current[0] == last[0]
            assert (current[1] != last[1]) == (kind == "recall" or actor == "owner")
            last = current
        agent.admission.conversations["test_group"]["registration"] = "changed"
        current = await read()
        assert current[0] == last[0] and current[1] != last[1]
        agent.ledger.expire_content(0)
        assert all(a != b for a, b in zip(current, await read(), strict=True))
    finally:
        await finish(agent)


async def test_recollect_profile_merge_keeps_epoch(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    store = agent.memory.store

    def impression(text):
        return RecollectItem(kind="profile", content=text, about="speaker_b", evidence=[2])

    try:
        # Without a presence lease the earlier profile is not projected.
        for text in ("喜欢纸船", "喜欢折纸"):
            assert commit(store, [impression(text)])["written"] == 1
        assert len(store.all_records()) == 2
        await ordinary(agent, event(agent))
        before = model.requests[-1].session.epoch
        with bind_presence("group_a", {"member_a"}):
            assert commit(store, [impression("喜欢折纸船")])["written"] == 1
        merged = store.all_records()
        assert all(r.revision == 2 for r in merged)
        assert [r.content for r in merged if not r.retracted] == ["喜欢折纸船"]
        await ordinary(agent, event(agent))
        assert model.requests[-1].session.epoch == before
    finally:
        await finish(agent)


async def test_global_epochs_memory_persona_protection_restart(tmp_path):
    agent, _, model = await make_agent(tmp_path)

    async def read():
        await ordinary(agent, event(agent))
        await ordinary(agent, group(agent, "fixture", mention=True))
        return {req.session.epoch for req in model.requests[-2:]}

    try:
        record = write(agent, "fixture")
        previous = await read()
        for changes in [dict(content="revised fixture"), dict(retracted=True)]:
            record = agent.memory.store.revise(
                record.record_id,
                record.revision,
                changes,
                scene="owner_private",
                conversation_id="owner_private",
                operator="owner",
            )
            current = await read()
            assert previous.isdisjoint(current)
            previous = current
        agent.protection.update(
            QuotaSnapshot(
                observed_at=agent.clock.now(),
                source="fixture",
                windows=[dict(name="fixture", remaining_ratio=0.1)],
            )
        )
        agent.protection.update(
            QuotaSnapshot(
                observed_at=agent.clock.now(),
                source="fixture",
                windows=[dict(name="fixture", remaining_ratio=1)],
            )
        )
        current = await read()
        assert previous.isdisjoint(current)
        for change in [
            lambda: setattr(agent.persona, "sha256", "changed"),
            lambda: agent.config.update(speech={"style": "fictional"}),
            lambda: agent.config.update(context={"max_single_message_chars": 125}),
            lambda: agent.ledger.invalidate_visibility(None),
        ]:
            change()
            previous, current = current, await read()
            assert previous.isdisjoint(current)
        assert ChatSessions().boot != agent.chat_sessions.boot
    finally:
        await finish(agent)


async def test_plugin_cannot_supply_session(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        session = ModelSession(key="test", epoch="test", head_count=0, stable_count=1)
        req = sample_request(agent.clock).model_copy(update={"session": session})
        turn = await agent.plugin_models.generate(
            "test-tool", CancelToken(), req, CancelToken(), purpose="fixture"
        )
        assert turn.finish == "stop" and model.requests[-1].session is None
    finally:
        await finish(agent)
