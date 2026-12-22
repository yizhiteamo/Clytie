"""B21 用脚本模型、假平台和注入时钟走正常入站及关停路径。"""

from datetime import timedelta

import pytest

from clytie.agent.model_outage import ModelOutage
from clytie.agent.policy import text_parts
from clytie.kernel.delivery import OwnedFinalization
from clytie.memory.scheduler import RecollectionModel
from clytie.sdk import CancelToken
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import ModelTurn

from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import event, finish, make_agent
from .test_agent_model_usage import direct

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")


def failure(code="transient"):
    return {"finish": "error", "error": {"code": code, "message": "fictional failure detail"}}


@pytest.fixture
async def runtime(tmp_path):
    agent, channel, model = await make_agent(
        tmp_path,
        changes={
            "model_outage": {"retry_backoff_seconds": []},
            "memory": {"recollect": {"enabled": False}},
        },
    )
    try:
        yield agent, channel, model
    finally:
        agent.model_outage.stop()
        if agent.model_outage.worker:
            await agent.model_outage.worker
        await finish(agent)


async def reply(agent, text="fictional message", **options):
    trace = await agent.receive(event(agent, text, **options))
    await agent.drain()
    return agent.ledger.get("record", trace)


def audits(agent, kind):
    return [row for row in agent.ledger.rows("audit") if row["kind"] == kind]


@pytest.mark.parametrize("code", ["transient", "rate_limited"])
async def test_retry_keeps_request_and_never_reexecutes_tool(runtime, code):
    agent, channel, model = runtime
    agent.config["model_outage"]["retry_backoff_seconds"] = [5, 15]
    model.turns.extend(
        [
            {
                "finish": "tool_calls",
                "tool_calls": [
                    {
                        "call_id": "call_a",
                        "tool": "echo",
                        "arguments": {"text": "fictional tool input"},
                    }
                ],
            },
            failure(code),
            {"finish": "stop", "text": "fictional output"},
        ]
    )
    trace = await agent.receive(event(agent))
    await agent.clock.drain(500)
    assert len(model.requests) == 2
    await agent.clock.advance_and_drain(4)
    assert len(model.requests) == 2
    await agent.clock.advance_and_drain(1)
    await agent.drain()
    row = agent.ledger.get("record", trace)
    assert row["exec_status"] == "ok" and row["model_calls"] == 3
    assert model.requests[1] == model.requests[2]
    assert len(agent.ledger.rows("invocation")) == len(channel.sent) == 1
    [retry] = audits(agent, "model.retry")
    assert set(retry) == {"kind", "trace_id", "at", "error_code", "attempt", "wait_seconds"}
    assert (retry["trace_id"], retry["error_code"], retry["attempt"], retry["wait_seconds"]) == (
        trace,
        code,
        1,
        5,
    )


@pytest.mark.parametrize(
    "code", ["deadline", "auth_invalid", "quota_exhausted", "invalid_request", "invalid_response"]
)
async def test_non_network_failure_does_not_retry(runtime, code):
    agent, channel, model = runtime
    agent.config["model_outage"]["retry_backoff_seconds"] = [5]
    model.turns.append({"finish": "deadline"} if code == "deadline" else failure(code))
    row = await reply(agent)
    assert row["error"]["code"] == "model_error" and row["model_calls"] == 1
    assert agent.model_outage.status() is None and not audits(agent, "model.retry")
    assert [text_parts(i.parts) for i in channel.sent] == (
        [] if code == "auth_invalid" else ["刚刚卡住了，这条没能回上。"]
    )


@pytest.mark.parametrize("window,budget,expected", [(6, 60, 2), (60, 5, 1)])
async def test_wait_budget_and_absolute_deadline(runtime, window, budget, expected):
    agent, _, model = runtime
    agent.config["model_outage"].update(retry_backoff_seconds=[5, 5], retry_window_seconds=window)
    agent.config["agent"] = {"model_call_seconds": budget}
    model.turns.extend([failure(), failure()])
    trace = await agent.receive(event(agent))
    await agent.clock.drain(500)
    await agent.clock.advance_and_drain(5)
    await agent.drain()
    row = agent.ledger.get("record", trace)
    assert row["error"]["code"] == "model_unreachable" and row["model_calls"] == expected


async def test_cancel_interrupts_retry_delay(runtime):
    agent, channel, model = runtime
    agent.config["model_outage"]["retry_backoff_seconds"] = [15]
    model.turns.append(failure())
    trace = await agent.receive(event(agent))
    await agent.clock.drain(500)
    agent.kernel.tokens[trace].cancel("owner_cancel")
    await agent.drain()
    assert agent.ledger.get("record", trace)["exec_status"] == "cancelled"
    assert len(model.requests) == 1 and not channel.sent and not agent.model_outage.status()


@pytest.mark.parametrize("result", ["success", "model_unreachable", "model_error", "cancelled"])
@pytest.mark.parametrize("live", [False, True], ids=["scheduled", "owner_first"])
async def test_replacement_claim_is_final_for_each_outcome(runtime, live, result):
    agent, channel, model = runtime
    model.turns.append(failure())
    original = await reply(agent, "fictional first message")
    assert original["error"]["code"] == "model_unreachable"
    assert agent.model_outage.status()["pending"] == 1
    assert text_parts(channel.sent[0].parts) == "网络有点卡，我缓一下就回你。"
    model.turns.append(
        {
            "success": {"finish": "stop", "text": "fictional answer"},
            "model_unreachable": failure(),
            "model_error": failure("invalid_request"),
            "cancelled": {"finish": "cancelled"},
        }[result]
    )
    if live:
        await reply(agent, "fictional new message")
    else:
        await agent.clock.advance_and_drain(59)
        assert len(model.requests) == 1
        await agent.clock.advance_and_drain(1)
        await agent.clock.drain(500)
        await agent.drain()
    rows = agent.ledger.rows("record")
    assert len(rows) == 2
    source, replacement = rows
    assert source["retry_handled_by"] == replacement["trace_id"]
    assert replacement["retry_of_trace_ids"] == [source["trace_id"]]
    context = str(model.requests[-1].messages)
    assert "当时连不上模型服务" in context and "断网时自动发的" in context
    assert "fictional first message" in context
    assert ("fictional new message" in context) == live
    pending = await agent.model_outage.refresh()
    assert len(pending) == (1 + int(live) if result == "model_unreachable" else 0)
    assert all(i.trace == replacement["trace_id"] for i in pending)
    assert len(channel.sent) == 1 + int(result == "success" or live and result == "model_error")
    if result == "success":
        assert not agent.model_outage.status()
        assert len(audits(agent, "model_outage.ended")) == 1
    assert len(audits(agent, "model_outage.started")) == 1


@pytest.mark.parametrize(
    "config,expected,error",
    [
        (
            {
                "model_outage": {"enabled": False},
                "replies": {"fallback_private": "刚刚没接上，可以再说一次吗？"},
            },
            "刚刚没接上，可以再说一次吗？",
            "model_error",
        ),
        (
            {"model_outage": {"re_reply": False, "retry_backoff_seconds": []}},
            "刚刚卡住了，这条没能回上。",
            "model_unreachable",
        ),
        ({"replies": {"network_wait_private": ""}}, "", "model_unreachable"),
    ],
)
async def test_notice_settings_and_disabled_behavior(runtime, config, expected, error):
    agent, channel, model = runtime
    agent.config.update(config)
    model.turns.append(failure())
    row = await reply(agent)
    assert row["error"]["code"] == error and row["model_calls"] == 1
    assert [text_parts(i.parts) for i in channel.sent] == ([expected] if expected else [])
    if not agent.model_outage.re_reply:
        assert agent.model_outage.worker is None


async def test_new_outage_can_send_another_notice(runtime):
    agent, channel, model = runtime
    for turn in (failure(), failure(), {"finish": "stop", "text": "fictional answer"}, failure()):
        model.turns.append(turn)
        await reply(agent)
    assert len(channel.sent) == 3
    assert text_parts(channel.sent[0].parts) == text_parts(channel.sent[-1].parts)
    assert len(audits(agent, "model_outage.started")) == 2


@pytest.mark.parametrize("ending", ["model_unreachable", "model_error", "cancelled"])
async def test_scheduled_failure_after_restart_sends_no_private_notice(runtime, ending):
    agent, channel, model = runtime
    agent.config["replies"] = {
        "network_wait_private": "虚构的等待提示",
        "fallback_private": "虚构的普通提示",
    }
    model.turns.extend(
        [
            failure(),
            {
                "model_unreachable": failure("rate_limited"),
                "model_error": failure("invalid_response"),
                "cancelled": {"finish": "cancelled"},
            }[ending],
        ]
    )
    original = await reply(agent)
    old = agent.model_outage
    old.stop()
    await old.worker
    agent.model_outage = ModelOutage(agent)
    await agent.model_outage.restore()
    await agent.clock.advance_and_drain(60)
    await agent.clock.drain(500)
    await agent.drain()
    child = agent.ledger.get("record", original["trace_id"])["retry_handled_by"]
    assert agent.ledger.get("record", child)["error"]["code"] == ending
    assert [text_parts(i.parts) for i in channel.sent] == ["虚构的等待提示"]


@pytest.mark.parametrize("ending", ["model_unreachable", "model_error", "cancelled"])
async def test_owner_merge_uses_configured_fallback_only_for_non_network_failure(runtime, ending):
    agent, channel, model = runtime
    agent.config["replies"] = {
        "network_wait_private": "虚构的等待提示",
        "fallback_private": "虚构的普通提示",
    }
    model.turns.extend(
        [
            failure(),
            {
                "model_unreachable": failure("rate_limited"),
                "model_error": failure("invalid_request"),
                "cancelled": {"finish": "cancelled"},
            }[ending],
        ]
    )
    original = await reply(agent)
    child = await reply(agent, "fictional follow-up")
    assert child["retry_of_trace_ids"] == [original["trace_id"]]
    assert child["error"]["code"] == ending
    expected = ["虚构的等待提示"]
    if ending == "model_error":
        expected.append("虚构的普通提示")
    assert [text_parts(i.parts) for i in channel.sent] == expected


async def test_restart_restores_pending_and_restarts_backoff(runtime):
    agent, _, model = runtime
    model.turns.extend([failure(), failure()])
    await reply(agent)
    old = agent.model_outage
    old.stop()
    await old.worker
    agent.model_outage = ModelOutage(agent)
    await agent.model_outage.restore()
    await agent.clock.advance_and_drain(60)
    await agent.clock.drain(500)
    assert len(model.requests) == 2
    await agent.clock.advance_and_drain(119)
    assert len(model.requests) == 2
    await agent.clock.advance_and_drain(1)
    await agent.clock.drain(500)
    assert len(model.requests) == 3 and not agent.model_outage.status()


async def test_non_reply_calls_never_retry(runtime):
    agent, _, model = runtime
    agent.config["model_outage"]["retry_backoff_seconds"] = [1]
    model.turns.extend([failure()] * 3)
    assert (await direct(agent, CancelToken(), rewrite=True)).error.code == "transient"
    turn = await RecollectionModel(agent).generate(
        sample_request(agent.clock), CancelToken(), purpose="memory.recollect"
    )
    assert turn.error.code == "transient"
    seen = agent.conversation_messages.mark(event(agent, scene="public_group"))
    owner = OwnedFinalization(agent.kernel.delivery)
    try:
        judgment = await agent.judgments.stale(seen.conversation, [seen], timedelta(hours=1), owner)
        assert judgment.status != "ok"
    finally:
        owner.release()
    assert len(model.requests) == 3 and not audits(agent, "model.retry")
    assert agent.model_outage.status() is None


@pytest.mark.parametrize("guard", ["outbound", "silence", "group", "invocation"])
async def test_notice_respects_delivery_and_recovery_guards(runtime, guard):
    agent, channel, model = runtime
    if guard == "outbound":
        agent.config["outbound"] = {"style_words": ["网络有点卡"]}
    if guard == "invocation":
        model.turns.append(
            {
                "finish": "tool_calls",
                "tool_calls": [
                    {"call_id": "call_a", "tool": "echo", "arguments": {"text": "fictional input"}}
                ],
            }
        )

    async def interrupted(req, token):
        if guard == "silence":
            agent.kernel.delivery.silenced = True
        return ModelTurn(usage={}, **failure())

    model.turns.append(interrupted)
    row = await reply(
        agent,
        scene="public_group" if guard == "group" else "owner_private",
        mention=guard == "group",
    )
    assert row["error"]["code"] == "model_unreachable"
    if guard == "invocation":
        assert agent.model_outage.status()["pending"] == 0
        assert "刚刚卡住了，这条没能回上。" in text_parts(channel.sent[-1].parts)
        assert row["task_id"] in text_parts(channel.sent[-1].parts)
    else:
        assert not channel.sent


async def test_two_inheritances_do_not_extend_expiry_or_schedule_empty_attempt(runtime):
    agent, _, model = runtime
    agent.config["model_outage"].update(private_hours=1, recheck_minutes=[20])
    model.turns.extend([failure()] * 3)
    first = await reply(agent)
    for _ in range(2):
        await agent.clock.advance_and_drain(20 * 60)
        await agent.clock.drain(500)
    assert len(model.requests) == 3
    await agent.clock.advance_and_drain(20 * 60)
    await agent.model_outage.worker
    assert len(model.requests) == 3 and not agent.model_outage.pending
    assert agent.ledger.get("record", first["trace_id"])["retry_handled_by"] is None
    assert [
        a["count"] for a in audits(agent, "model_outage.re_reply") if a["result"] == "expired"
    ] == [1]


async def test_mixed_age_batch_recovers_only_unexpired_input(runtime):
    agent, _, model = runtime
    agent.config["model_outage"].update(private_hours=1, recheck_minutes=[60])
    model.turns.extend([failure(), failure()])
    first = await reply(agent, "fictional older message")
    await agent.clock.advance_and_drain(30 * 60)
    second = await reply(agent, "fictional newer message")
    received = []
    run = agent.run

    async def observe(trace, conversation, actor, events, **options):
        received.extend(e.event_id for e in events)
        return await run(trace, conversation, actor, events, **options)

    agent.run = observe
    # Another real successful model use ends the outage at the older input's expiry.
    agent.clock.advance(30 * 60)
    await RecollectionModel(agent).generate(
        sample_request(agent.clock), CancelToken(), purpose="memory.recollect"
    )
    await agent.model_outage.worker
    await agent.drain()
    assert received == [second["source_event_id"]]
    assert agent.ledger.get("record", first["trace_id"])["retry_handled_by"] is None
    assert not agent.model_outage.pending
