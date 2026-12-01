"""Offline history and config checks for B13."""

import math
from datetime import datetime, timezone

import pytest

from clytie.agent.reply_window import Line, render_window
from clytie.config import load_home

from .test_config import make_home, write_yaml
from .test_prompt_prefix import assert_prefix

WINDOW_TIME = datetime(2000, 1, 1, tzinfo=timezone.utc)
WINDOW_STAMP = "[01-01 00:00] "


@pytest.mark.parametrize("step", [1, 20])
def test_segmented_history_counts_and_start_through_250(step):
    history = []
    limits = {"max_messages": 100, "history_step": step}
    for n in range(1, 251):
        history.append(Line(str(n), str(n), n, "assistant", str(n), None, None, [], WINDOW_TIME))
        window = render_window(
            history,
            [],
            group=False,
            number=False,
            limits=limits,
            refs={},
            images=None,
            catch_up=None,
            zone=timezone.utc,
        )
        first = max(0, math.ceil((n - 100) / step) * step)
        assert [m.parts[0].text for m in window.messages] == [
            (WINDOW_STAMP if i == first + 1 else "") + str(i) for i in range(first + 1, n + 1)
        ]


@pytest.mark.parametrize("step,expected", [(1, 5), (4, 3)])
def test_segmented_history_char_budget_drops_whole_steps(step, expected):
    history = [
        Line(str(i), str(i), i, "assistant", "1234", None, None, [], WINDOW_TIME) for i in range(15)
    ]
    window = render_window(
        history,
        [],
        group=False,
        number=False,
        limits={"max_chars": 36, "history_step": step},
        refs={},
        images=None,
        catch_up=None,
        zone=timezone.utc,
    )
    assert len(window.messages) == expected


def test_short_history_uses_max_messages_as_implicit_step(tmp_path):
    home, root, _, companion = make_home(tmp_path)
    limits = {"max_messages": 10}
    companion["context"] = limits
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    assert not load_home(home, repo_root=root).errors
    rows = [Line(str(i), str(i), i, "user", str(i), None, None, [], WINDOW_TIME) for i in range(11)]
    window = render_window(
        rows,
        [],
        group=False,
        number=False,
        limits=limits,
        refs={},
        images=None,
        catch_up=None,
        zone=timezone.utc,
    )
    assert [m.parts[0].text for m in window.messages] == [WINDOW_STAMP + "10"]


def test_long_group_continuation_after_assistant_marks_preceding_user():
    current = Line("incoming", "1", 0, "user", "abcdefghijkl", None, None, [], WINDOW_TIME)
    sent = Line("sent", "2", 1, "assistant", "answer", None, None, [], WINDOW_TIME)
    window = render_window(
        [sent],
        [current],
        group=True,
        number=False,
        limits={"max_single_message_chars": len(WINDOW_STAMP) + 8},
        refs={},
        images=None,
        catch_up=None,
        zone=timezone.utc,
    )
    assert [m.role for m in window.messages] == ["user", "assistant", "user"]
    assert [m.cache_breakpoint for m in window.messages] == [True, False, False]
    assert "ijkl" in window.messages[-1].parts[0].text


def test_history_step_cannot_exceed_max_messages(tmp_path):
    home, root, _, companion = make_home(tmp_path)
    companion["context"] = {"max_messages": 10, "history_step": 11}
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=root)
    assert any(e.pointer == "/context/history_step" for e in report.errors)


@pytest.mark.parametrize("scene", ["public_group", "owner_private"])
async def test_main_reply_stable_prefix_order_and_breakpoints(tmp_path, scene):
    from .test_agent import event, finish, make_agent

    agent, _, model = await make_agent(tmp_path)
    try:
        await agent.receive(
            event(agent, "first fictional message", scene=scene, mention=scene == "public_group")
        )
        await agent.drain()
        agent.clock.advance(2)
        await agent.receive(
            event(agent, "second fictional message", scene=scene, mention=scene == "public_group")
        )
        await agent.drain()
        first, second = model.requests
        boundary = next(i for i, m in enumerate(first.messages) if m.role == "user")
        assert_prefix(first, second)
        assert [i for i, m in enumerate(first.messages) if m.cache_breakpoint] == [
            0,
            boundary,
            len(first.messages) - 1,
        ]
        assert boundary == 1
        assert all(m.role == "system" for m in first.messages[boundary + 1 :])
        assert "能力状态" in str(first.messages[boundary + 1 :])
    finally:
        await finish(agent)


async def test_long_batch_continuation_is_user_content_outside_stable_prefix(tmp_path):
    from .test_agent import event, finish, make_agent

    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_single_message_chars": 100}}
    )
    try:
        payload = "a" * 120 + "fictional-end"
        await agent.receive(event(agent, payload))
        await agent.drain()
        agent.clock.advance(1)
        await agent.receive(event(agent, "another fictional message"))
        await agent.drain()
        first, second = model.requests
        head, continuation = [m for m in first.messages if m.role == "user"]
        assert len(head.parts[0].text) == 100
        assert (
            head.parts[0].text.rsplit("：", 1)[1]
            + continuation.parts[0].text.split("续文：\n", 1)[1]
            == payload
        )
        assert head.cache_breakpoint
        assert len([m for m in first.messages if m.cache_breakpoint]) == 3
        assert second.messages[1].parts == head.parts
        assert "fictional-end" not in str(second.messages)
    finally:
        await finish(agent)


@pytest.mark.parametrize("written", [23, None])
async def test_model_usage_audits_cache_write_count_without_message_content(tmp_path, written):
    from clytie.sdk.types import ModelTurn

    from .test_agent import event, finish, make_agent

    async def respond(req, cancel):
        return ModelTurn(
            text="fictional answer", finish="stop", usage={"cache_write_input_tokens": written}
        )

    agent, _, _ = await make_agent(tmp_path, respond)
    try:
        await agent.receive(event(agent, "fictional private input"))
        await agent.drain()
        (row,) = [r for r in agent.ledger.rows("audit") if r["kind"] == "model.usage"]
        assert row["cache_write_input_tokens"] == written
        assert "fictional private input" not in str(row)
        assert "fictional answer" not in str(row)
    finally:
        await finish(agent)
