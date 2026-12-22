"""B7a §3. Judge the actual fake-model request, including late or malformed turns."""

import asyncio
import json
from datetime import timedelta

import pytest

from clytie.agent.judgment import AttentionJudgments
from clytie.sdk import CancelToken
from clytie.sdk.behavior import JudgeFacts
from clytie.sdk.types import Addressed, ModelTurn

from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import event, finish, make_agent

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")

FACTS = JudgeFacts(
    participants=3,
    share=0.25,
    rounds_with_same_person=1,
    counterpart_fast=False,
    fatigue="some",
    ignored_recently=False,
    owner_spoke=False,
    name_hit=False,
)
ANSWER = {"join": True, "focus": None, "new_topic": False}
FIELDS_ONLY = "只返回列出的字段，不写理由，也不写想说的话。"


def group(agent, text, **options):
    return event(agent, text, scene="public_group", role="member", **options)


def history(agent, item, state="ignored", reason=None):
    ledger = agent.ledger
    ledger.claim_inbound(item)
    with ledger.transaction():
        row = ledger.get("inbound", item.event_id)
        ledger.put("inbound", item.event_id, dict(row, state=state, reason=reason))


def text(msg):
    assert all(part.type == "text" for part in msg.parts)
    return "\n".join(part.text for part in msg.parts)


@pytest.mark.parametrize("follow_up", [None, "none", "partner", "others"])
async def test_follow_up_prompt_and_legacy_facts(tmp_path, follow_up):
    fields = FACTS.model_dump(exclude={"follow_up"})
    if follow_up is not None:
        fields["follow_up"] = follow_up
    facts = JudgeFacts.model_validate(fields)
    assert facts.follow_up == (follow_up or "none")
    agent, _, model = await make_agent(tmp_path, {"text": json.dumps(ANSWER), "finish": "stop"})
    try:
        item = group(agent, "fictional group message")
        result = await AttentionJudgments(agent).decide(item.conversation, [item], facts)
        assert result.join
        prompt = text(model.requests[0].messages[0])
        assert prompt.count(FIELDS_ONLY) == 1
        if facts.follow_up == "none":
            assert prompt.replace(FIELDS_ONLY, "") == (
                "你看到群里这些消息，像平常一样想想要不要接话。话题与你无关、已经聊累了，"
                "或者没有想说的话，都可以不接。"
                "有人在叫或问另一个人时（叫了别人的名字、@ 了别人、回复别人），那是在和那个人说话，一般不接。"
                "只返回 JSON 对象。join 和 new_topic 是布尔值，"
                "分别表示想接话和换了话题。focus 填你想接的那条消息的序号，没有就填 null。"
            )
        else:
            assert "刚" in prompt and "别人" in prompt and "看法" in prompt
            sender = "刚回应过的人" if follow_up == "partner" else "群里的其他人"
            assert sender in text(model.requests[0].messages[-1])
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert row["join"] and "follow_up" not in row and "facts" not in row
        assert "fictional group message" not in json.dumps(row)
    finally:
        await finish(agent)


async def test_judge_request_projection_media_persona_focus_and_usage(tmp_path):
    async def response(req, cancel):
        return ModelTurn(
            text=json.dumps(dict(ANSWER, focus=1, calling_me=True)),
            finish="stop",
            usage={"input_tokens": 12, "output_tokens": 3},
        )

    agent, _, model = await make_agent(
        tmp_path,
        response,
        changes={"attention": {"judge": {"persona_chars": 9, "messages": 2}}},
    )
    try:
        history(agent, group(agent, "older discarded"))
        visible = group(agent, "recent skipped chat")
        history(agent, visible)
        history(agent, group(agent, "recent merged chat"), "merged")
        history(agent, group(agent, "boundary secret"), reason="boundary_paused")
        history(agent, group(agent, "restart secret"), state="dropped_on_restart")
        private = event(agent, "fictional-private-source")
        history(agent, private)
        current = group(agent, "current fictional_internal", reply_to=private.message.ref)
        current = current.model_copy(
            update={
                "message": current.message.model_copy(
                    update={
                        "parts": [
                            *current.message.parts,
                            {"type": "image", "raw_ref": "fictional-image-key"},
                            {
                                "type": "sticker",
                                "raw_ref": "fictional-sticker-key",
                                "sticker_id": "fake",
                            },
                        ]
                    }
                )
            }
        )
        judge = AttentionJudgments(agent)
        result = await judge.decide(
            current.conversation, [current], FACTS.model_copy(update={"name_hit": True})
        )
        assert result.focus == visible.message.ref
        assert result.status == "ok" and result.join and result.calling_me
        (req,) = model.requests
        assert not req.tools and req.budget.max_tool_rounds == 0
        texts = [text(msg) for msg in req.messages]
        assert texts[1] == "Fictional"
        assert [part.split("：")[-1] for part in texts[2:4]] == [
            "recent skipped chat",
            "recent merged chat",
        ]
        assert "看不到的消息" in texts[4] and "current fictional_internal" in texts[4]
        assert "[图片2]" in texts[4] and "[表情3]" in texts[4]
        assert all(
            "fictional_internal" not in text(msg) for msg in req.messages if msg.role == "system"
        )
        joined = "\n".join(texts)
        for forbidden in (
            "older discarded",
            "fictional private detail",
            "boundary secret",
            "fictional-private-source",
            "restart secret",
            "fictional-image-key",
            "fictional-sticker-key",
            "能力状态",
            "core_recall",
            "最近任务",
        ):
            assert forbidden not in joined
        assert req.budget.deadline == agent.clock.now() + timedelta(seconds=20)
        rows = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        (row,) = rows
        assert (row["kind"], row["status"], row["focus"], row["join"], row["calling_me"]) == (
            "model.usage",
            "ok",
            1,
            True,
            True,
        )
        assert (row["input_tokens"], row["output_tokens"], row["timing"]) == (12, 3, "on_time")
        audit = json.dumps(row, ensure_ascii=False)
        assert "fictional_internal" not in audit and "recent skipped chat" not in audit
        assert visible.message.ref.platform_message_id not in audit
        assert await judge.status() == {"test_group": {"count": 1, "tokens": 15}}
        agent.clock.advance(24 * 3600)
        assert await judge.status() == {}
    finally:
        await finish(agent)


async def test_judge_budget_keeps_recent_history_and_complete_batch(tmp_path):
    agent, _, model = await make_agent(tmp_path, {"text": json.dumps(ANSWER), "finish": "stop"})
    try:
        history(agent, group(agent, "discarded"))
        history(agent, group(agent, "长" * 4000))
        a, b = group(agent, "A" * 3100), group(agent, "batch B")
        await AttentionJudgments(agent).decide(a.conversation, [a, b], FACTS)
        chats = [text(m) for m in model.requests[0].messages if m.role == "user"]
        assert len(chats) == 3 and len(chats[0]) <= 3000
        assert "长" in chats[0] and "discarded" not in chats[0]
        assert a.message.parts[0].text in chats[1] and "batch B" in chats[2]
    finally:
        await finish(agent)


async def test_scene_persona_and_visible_quote_without_duplicate_history(tmp_path):
    agent, _, model = await make_agent(tmp_path, {"text": json.dumps(ANSWER), "finish": "stop"})
    try:
        visible = group(agent, "fictional public quote")
        history(agent, visible)
        msg = group(agent, "current", reply_to=visible.message.ref)

        async def forbidden_memory(*args):
            pytest.fail("judgment must not retrieve memories")

        agent.memory_context = forbidden_memory
        await AttentionJudgments(agent).decide(msg.conversation, [msg], FACTS)
        (request,) = model.requests
        assert text(request.messages[1]) == "Fictional persona \n"
        chats = [text(m) for m in request.messages if m.role == "user"]
        assert len(chats) == 2 and "fictional public quote" in chats[0]
        assert "本批消息" in chats[1] and "引用：fictional public quote" in chats[1]
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "turn,failure,field,kind",
    [
        ({"finish": "error"}, "model_error", None, None),
        ({"finish": "tool_calls"}, "schema", "join", "missing"),
        (
            {"finish": "stop", "text": json.dumps(dict(ANSWER, calling_me=1))},
            "schema",
            "calling_me",
            "type",
        ),
        ({"finish": "stop", "text": "fictional-model-garbage"}, "no_json", None, None),
        (
            {"finish": "stop", "text": json.dumps(dict(ANSWER, join="yes"))},
            "schema",
            "join",
            "type",
        ),
        ({"finish": "stop", "text": json.dumps(dict(ANSWER, focus=99))}, "focus_range", None, None),
        (
            {"finish": "stop", "text": '{"fictional_extra":{"x":"}"}} ' + json.dumps(ANSWER)},
            "schema",
            "join",
            "missing",
        ),
    ],
)
async def test_judge_invalid_turn_fails_once(tmp_path, turn, failure, field, kind):
    agent, _, model = await make_agent(tmp_path, turn)
    try:
        msg = group(agent, "fictional input")
        judge = AttentionJudgments(agent)
        result = await judge.decide(msg.conversation, [msg], FACTS)
        assert result.status == "failed" and len(model.requests) == 1
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert row["status"] == "failed" and row["input_tokens"] is None
        assert (row["kind"], row["failure"]) == ("model.usage", failure)
        assert (row.get("schema_field"), row.get("schema_kind")) == (field, kind)
        assert "extra_fields" not in row
        assert all(s not in json.dumps(row) for s in ("fictional-model-garbage", "fictional_extra"))
    finally:
        await finish(agent)


@pytest.mark.parametrize("recheck", [False, True])
async def test_attention_extracts_first_object_from_prose_and_fence(tmp_path, recheck):
    answer = {"send": False} if recheck else {"join": True, "focus": "0" * 5000 + "1"}
    answer.update(fictional_reason="fictional-model-content", fictional_draft={"nested": True})
    output = "说明 {非 JSON}。\n```json\n" + json.dumps(answer) + "\n```\n附注 {}"
    agent, _, model = await make_agent(tmp_path, {"finish": "stop", "text": output})
    try:
        msg = group(agent, "fictional input")
        judge = AttentionJudgments(agent)
        if recheck:
            assert await judge.recheck(msg.conversation, [msg], "draft") is False
        else:
            result = await judge.decide(msg.conversation, [msg], FACTS)
            assert result.status == "ok" and result.focus == msg.message.ref
            assert result.new_topic is False
        assert FIELDS_ONLY in text(model.requests[0].messages[0])
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert (row["status"], row["extra_fields"]) == ("ok", 2)
        assert all(key not in row for key in ("failure", "schema_field", "schema_kind"))
        assert all(
            s not in json.dumps(row)
            for s in ("fictional_reason", "fictional_draft", "fictional-model-content")
        )
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "fields,name_hit,failure,field,kind",
    [
        ({"join": True}, False, None, None, None),
        ({"join": 1}, False, "schema", "join", "type"),
        ({"join": True, "new_topic": 0}, False, "schema", "new_topic", "type"),
        *[
            ({"join": True, "focus": value}, False, "schema", "focus", "type")
            for value in (True, 1.0, " 1", "+1", "1.0")
        ],
        ({"join": True, "focus": "99"}, False, "focus_range", None, None),
        ({"join": True, "focus": "9" * 5000}, False, "focus_range", None, None),
        ({"join": True}, True, "schema", "calling_me", "missing"),
        ({"join": True, "calling_me": None}, True, "schema", "calling_me", "type"),
    ],
)
async def test_join_optional_fields_and_strict_types(
    tmp_path, fields, name_hit, failure, field, kind
):
    agent, _, _ = await make_agent(tmp_path, {"finish": "stop", "text": json.dumps(fields)})
    try:
        item = group(agent, "fictional input")
        result = await agent.judgments.decide(
            item.conversation, [item], FACTS.model_copy(update={"name_hit": name_hit})
        )
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert (row.get("failure"), row.get("schema_field"), row.get("schema_kind")) == (
            failure,
            field,
            kind,
        )
        assert "extra_fields" not in row
        if failure is None:
            assert (
                result.status == "ok"
                and result.join
                and result.focus is None
                and not result.new_topic
            )
        else:
            assert result.status == "failed"
    finally:
        await finish(agent)


@pytest.mark.parametrize("field", ["send", "respond"])
@pytest.mark.parametrize(
    "fields,kind", [({}, "missing"), ({"value": 1}, "type"), ({"value": False}, None)]
)
async def test_send_and_stale_validate_decision_and_only_audit_extra_count(
    tmp_path, field, fields, kind
):
    payload = {"fictional_extra": "fictional-model-content"}
    if "value" in fields:
        payload[field] = fields["value"]
    agent, _, model = await make_agent(tmp_path, {"finish": "stop", "text": json.dumps(payload)})
    try:
        item = group(agent, "fictional input").model_copy(update={"addressed": Addressed()})
        if field == "send":
            sent = await agent.judgments.recheck(item.conversation, [item], "fictional draft")
            assert sent is (kind is not None)
        else:
            result = await agent.judgments.stale(
                item.conversation, [item], timedelta(hours=1), None
            )
            assert result.status == ("failed" if kind else "ok")
            assert result.join is False
        assert FIELDS_ONLY in text(model.requests[0].messages[0])
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert row["kind"] == "model.usage"
        if kind is None:
            assert row[field] is False and row["extra_fields"] == 1
        else:
            assert (row["failure"], row["schema_field"], row["schema_kind"]) == (
                "schema",
                field,
                kind,
            )
            assert "extra_fields" not in row
        assert all(s not in json.dumps(row) for s in ("fictional_extra", "fictional-model-content"))
    finally:
        await finish(agent)


@pytest.mark.parametrize("recheck", [False, True])
async def test_attention_timeout_without_turn_audits_failure_without_tokens(tmp_path, recheck):
    started = asyncio.Event()

    async def timeout(req, token):
        started.set()
        await token.wait()
        token.raise_if_cancelled()

    agent, _, model = await make_agent(tmp_path, timeout)
    try:
        msg = group(agent, "fictional input")
        judge = AttentionJudgments(agent)
        call = asyncio.create_task(
            judge.recheck(msg.conversation, [msg], "draft")
            if recheck
            else judge.decide(msg.conversation, [msg], FACTS)
        )
        await started.wait()
        await agent.clock.advance_and_drain(20)
        result = await call
        if recheck:
            assert result is True
        else:
            assert result.status == "failed"
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert (row["kind"], row["failure"]) == ("attention.failed", "timeout")
        assert not any("tokens" in k for k in row)
        assert len(model.requests) == 1
    finally:
        await finish(agent)


@pytest.mark.parametrize("cancelled,recheck", [(True, False), (False, False), (False, True)])
async def test_judge_deadline_or_cancel_counts_late_tokens_once_and_discards_text(
    tmp_path, cancelled, recheck
):
    started, release = asyncio.Event(), asyncio.Event()
    observed = []

    async def late(req, token):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            observed.append(token.cancelled)
            await release.wait()
        return ModelTurn(text="late fictional secret", finish="stop", usage={"input_tokens": 7})

    agent, _, model = await make_agent(tmp_path, late)
    try:
        msg, token = group(agent, "fictional-input-secret"), CancelToken()
        judge = AttentionJudgments(agent)
        call = asyncio.create_task(
            judge.recheck(msg.conversation, [msg], "draft", token=token)
            if recheck
            else judge.decide(msg.conversation, [msg], FACTS, token=token)
        )
        await started.wait()
        if cancelled:
            token.cancel("test")
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            await agent.clock.advance_and_drain(20)
            result = await call
            if recheck:
                assert result is True
            else:
                assert result.status == "failed"
        assert await judge.status() == {"test_group": {"count": 1, "tokens": 0}}
        await agent.clock.advance_and_drain(agent.kernel.grace)
        release.set()
        await asyncio.gather(*tuple(agent.kernel.delivery.background))
        assert observed == [True] and len(model.requests) == 1
        audit = agent.ledger.rows("audit")
        rows = [r for r in audit if r.get("purpose") == "attention" and r["kind"] == "model.usage"]
        (row,) = rows
        assert (row["status"], row["timing"], row["input_tokens"]) == ("failed", "late", 7)
        if not cancelled:
            assert row["failure"] == "timeout"
            (failed,) = [r for r in audit if r["kind"] == "attention.failed"]
            assert failed["failure"] == "timeout" and "input_tokens" not in failed
        assert "late fictional secret" not in json.dumps(audit)
        assert "fictional-input-secret" not in json.dumps(audit)
        assert await judge.status() == {"test_group": {"count": 1, "tokens": 7}}
    finally:
        release.set()
        await finish(agent)


async def test_recheck_only_new_visible_messages_and_draft_fails_open_on_exception(tmp_path):
    async def error(req, token):
        raise ValueError("fake exception content")

    agent, _, model = await make_agent(
        tmp_path, {"finish": "stop", "text": '{"send":false}'}, error
    )
    try:
        history(agent, group(agent, "older group history"))
        msg = group(agent, "new group message")
        elsewhere = event(agent, "private secret")
        judge = AttentionJudgments(agent)
        for expected in (False, True):
            assert (
                await judge.recheck(msg.conversation, [elsewhere, msg], "fictional draft")
                is expected
            )
        assert len(model.requests) == 2
        for req in model.requests:
            body = "\n".join(text(m) for m in req.messages)
            assert not req.tools and "fictional draft" in body and "new group message" in body
            assert "private secret" not in body and "older group history" not in body
        rows = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert [r["kind"] for r in rows] == ["model.usage", "attention.failed"]
        assert rows[0]["send"] is False
        assert rows[1]["failure"] == "model_error" and "input_tokens" not in rows[1]
        assert not any(
            s in json.dumps(rows) for s in ("fictional draft", "new group", "exception content")
        )
        assert await judge.status() == {"test_group": {"count": 2, "tokens": 0}}
    finally:
        await finish(agent)


@pytest.mark.parametrize("fenced", [False, True])
async def test_judge_accepts_extra_calling_me_and_fenced_object(tmp_path, fenced):
    payload = json.dumps(dict(ANSWER, join=False, calling_me=True))
    if fenced:
        payload = "```json\n" + payload + "\n```"
    agent, _, model = await make_agent(tmp_path, {"finish": "stop", "text": payload})
    try:
        msg = group(agent, "fictional input")
        result = await agent.judgments.decide(msg.conversation, [msg], FACTS)
        assert result.status == "ok" and result.join is False and result.calling_me is None
        assert len(model.requests) == 1
    finally:
        await finish(agent)


async def test_unregistered_judgment_usage_combines_groups(tmp_path):
    async def turn(req, cancel):
        return ModelTurn(
            finish="stop", text=json.dumps(ANSWER), usage={"input_tokens": 4, "output_tokens": 2}
        )

    agent, _, _ = await make_agent(tmp_path, turn, turn, turn)
    try:
        for cid in ("anon_fixture_a", "anon_fixture_b", "test_group"):
            msg = group(agent, "fictional input", cid=cid)
            assert (await agent.judgments.decide(msg.conversation, [msg], FACTS)).status == "ok"
        assert await agent.judgments.status() == {
            "未登记的群": {"count": 2, "tokens": 12},
            "test_group": {"count": 1, "tokens": 6},
        }
    finally:
        await finish(agent)


@pytest.mark.parametrize("binding", ["follow", "same_plugin", "other_plugin"])
async def test_attention_binding_routes_all_judgments_and_audits_plugin(tmp_path, binding):
    from clytie.plugin_host.memory import current_conversation, current_scene

    from .host_helpers import enable

    selected = None if binding == "follow" else {"plugin": "fake-model"}
    chat_plugin = "fake-chat" if binding == "other_plugin" else "fake-model"
    answer = {"finish": "stop", "text": '{"join":true,"send":false,"respond":true}'}
    agent, _, chat = await make_agent(
        tmp_path,
        *([answer] * 3 if selected is None else []),
        changes={
            "model": {"plugin": chat_plugin},
            "attention": {"judge": {"model": selected, "seconds": 13}},
        },
    )
    try:
        calls = []
        if selected:
            agent.host.unit_configs[agent.cid, "fake-model"] = [
                {"role": "model", "account": "attention_model", "config": {}}
            ]
            await enable(agent.host, "fake-model")
            (reg,) = agent.host.registrations(agent.cid, "model")

            async def generate(request, cancel):
                calls.append(request)
                assert (current_scene(), current_conversation()) == ("public_group", "test_group")
                return ModelTurn(usage={}, **answer)

            reg.implementation.generate = generate
        item = group(agent, "fictional group message").model_copy(update={"addressed": Addressed()})
        agent.model_outage.failed()
        assert (await agent.judgments.decide(item.conversation, [item], FACTS)).join
        assert agent.model_outage.current is None
        assert not await agent.judgments.recheck(item.conversation, [item], "fictional draft")
        assert (
            await agent.judgments.stale(item.conversation, [item], timedelta(hours=1), None)
        ).join
        assert len(chat.requests) == (0 if selected else 3)
        requests = calls if selected else chat.requests
        assert len(requests) == 3
        assert all(
            req.budget.deadline == agent.clock.now() + timedelta(seconds=13) for req in requests
        )
        rows = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert [(r["kind"], r["plugin"], r["status"]) for r in rows] == [
            ("model.usage", "fake-model", "ok")
        ] * 3
        trace = await agent.receive(event(agent))
        await agent.drain()
        assert agent.ledger.get("record", trace)["exec_status"] == "ok"
        assert len(chat.requests) == (1 if selected else 4)
    finally:
        await finish(agent)


async def test_missing_attention_unit_fails_without_falling_back_to_chat(tmp_path):
    agent, _, chat = await make_agent(
        tmp_path, changes={"attention": {"judge": {"model": {"plugin": "missing-model"}}}}
    )
    try:
        item = group(agent, "fictional group message")
        assert (await agent.judgments.decide(item.conversation, [item], FACTS)).status == "failed"
        assert not chat.requests
        (row,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert (row["kind"], row["plugin"], row["failure"]) == (
            "attention.failed",
            "missing-model",
            "model_error",
        )
        assert agent.model_outage.current is None
    finally:
        await finish(agent)


@pytest.mark.parametrize("separate", [False, True])
async def test_attention_auth_and_quota_report_the_responsible_plugin(tmp_path, separate):
    from clytie.supervisor.companion import Companion

    from .host_helpers import enable

    selected = {"plugin": "fake-model"} if separate else None
    agent, _, chat = await make_agent(
        tmp_path,
        changes={
            "model": {"plugin": "fake-chat"},
            "attention": {"judge": {"model": selected}},
        },
    )
    try:
        calls = []

        async def denied(request, cancel):
            calls.append(request)
            return ModelTurn(
                finish="error",
                usage={},
                error={"code": "auth_invalid", "message": ""},
                quota={
                    "windows": [{"name": "fictional", "remaining_ratio": 0.1}],
                    "source": "fixture",
                    "observed_at": agent.clock.now(),
                },
            )

        if separate:
            agent.host.unit_configs[agent.cid, "fake-model"] = [
                {"role": "model", "account": "attention_model", "config": {}}
            ]
            await enable(agent.host, "fake-model")
            (reg,) = agent.host.registrations(agent.cid, "model")
            reg.implementation.generate = denied
        else:
            chat.turns.append(denied)
        item = group(agent, "fictional group message")
        assert (await agent.judgments.decide(item.conversation, [item], FACTS)).status == "failed"
        runtime = Companion(agent.host.home, agent.cid, agent.clock, host=agent.host)
        runtime.agent, runtime.kernel = agent, agent.kernel
        health = runtime.health()
        changes = [e for e in agent.kernel.events if e.name == "quota.changed"]
        if separate:
            assert (health["model"], health["model_plugin"]) == ("unknown", "fake-chat")
            assert health["model_routes"]["attention"]["backends"][0]["reason"] == "auth_invalid"
            assert not changes and not agent.protection.active
        else:
            assert (health["model"], health["model_plugin"]) == ("auth_invalid", "fake-chat")
            (change,) = changes
            assert change.payload["model_plugin"] == "fake-chat" and agent.protection.active
        if separate:
            assert await agent.receive(event(agent)) is not None
            await agent.drain()
        else:
            assert await agent.receive(event(agent)) is None
        assert len(calls) == 1 and len(chat.requests) == 1
        assert agent.model_outage.current is None
    finally:
        await finish(agent)
