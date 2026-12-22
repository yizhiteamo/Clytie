"""B7e §11.1. Exercise model requests, draft shaping and fake-channel receipts."""

import asyncio
import json
import re

import pytest

from clytie.agent import reply_references
from clytie.agent.context import Context
from clytie.agent.policy import text_parts
from clytie.sdk.types import Conversation, MessageRef, ModelTurn

from .host_helpers import enable
from .manifest_reuse import reuse_repository_manifests  # noqa: F401
from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_agent_judgment import ANSWER, group, history
from .test_agent_prewrite import draft, timing_agent

pytestmark = pytest.mark.usefixtures("reuse_repository_manifests")

LABEL = re.compile(r"^\[#([0-9]{1,4})\] ")


def label(request, body):
    (msg,) = [m for m in request.messages if m.role == "user" and body in text_parts(m.parts)]
    match = LABEL.match(text_parts(msg.parts))
    assert match, text_parts(msg.parts)
    return match[1]


def answer_to(body, *, suffix="fictional answer"):
    async def respond(request, token):
        number = label(request, body)
        return ModelTurn(text=f"[回复 #{number}]{suffix}", finish="stop", usage={})

    return respond


def capture_drafts(agent):
    seen = []
    behavior = agent.host.behavior

    async def observe(cid, phase, value, **kwargs):
        if phase == "after_generation":
            seen.append(value)
        return await behavior(cid, phase, value, **kwargs)

    agent.host.behavior = observe
    return seen


async def test_reply_numbers_stay_with_messages_and_only_group_replies_are_numbered(tmp_path):
    agent, channel, model = await make_agent(tmp_path)
    try:
        await agent.receive(group(agent, "fictional first", mention=True))
        await agent.drain()
        await agent.receive(group(agent, "fictional second", mention=True))
        await agent.drain()
        first, second = model.requests
        number = label(first, "fictional first")
        assert label(second, "fictional first") == number != label(second, "fictional second")
        assert any(
            m.role == "system" and "[回复 #n]" in text_parts(m.parts) for m in first.messages
        )
        assert [text_parts(m.parts) for m in second.messages if m.role == "assistant"] == [
            "fictional reply"
        ]
        await agent.receive(event(agent, "fictional private"))
        await agent.drain()
        await agent.submit("test_group", topic="fictional topic", reason="fictional timer")
        await agent.drain()
        model.turns.extend([ECHO, {"finish": "stop", "text": "[回复 #1]fictional result[#2]"}])
        await agent.receive(group(agent, "fictional task", mention=True))
        await agent.drain()
        assert channel.sent[-1].task_id and len(model.requests) == 6
        assert channel.sent[-1].parts[0].text == "fictional result"
        for request in (model.requests[2], model.requests[3]):
            assert all(not LABEL.match(text_parts(m.parts)) for m in request.messages)
            assert all("[回复 #n]" not in text_parts(m.parts) for m in request.messages)
        first_round, tool_round = model.requests[4:6]
        assert tool_round.messages[: len(first_round.messages)] == first_round.messages
        assert label(first_round, "fictional task")
    finally:
        await finish(agent)


async def test_owner_first_skipped_second_chosen_by_judge_reply_quotes_first(tmp_path, monkeypatch):
    agent, channel, model = await timing_agent(tmp_path)
    try:
        await enable(agent.host, "reply-form")
        seen = capture_drafts(agent)
        random = agent.host.runtimes[agent.cid, "chat-timing"].ctx.random
        rolls = iter([0.99, 0.0])
        monkeypatch.setattr(random, "random", lambda: next(rolls))
        first = event(agent, "fictional first topic", scene="public_group")
        second = event(agent, "fictional second topic", scene="public_group")
        await agent.receive(first)
        await agent.clock.advance_and_drain(5)
        await agent.drain()
        assert (
            not model.requests and agent.ledger.get("inbound", first.event_id)["state"] == "ignored"
        )
        model.turns.extend(
            [
                {"text": json.dumps(dict(ANSWER, focus=2)), "finish": "stop"},
                answer_to("fictional first topic", suffix="fictional [#2]answer[回复 #3]"),
            ]
        )
        await agent.receive(second)
        await agent.clock.advance_and_drain(5)
        await asyncio.gather(*(batch["timer"] for batch in list(agent.batches.values())))
        await agent.drain()
        assert len(model.requests) == 2 and len(channel.sent) == 1
        (decision,) = [r for r in agent.ledger.rows("audit") if r.get("purpose") == "attention"]
        assert decision["focus"] == 2
        assert (seen[0].focus, seen[0].interleaved) == (first.message.ref, 1)
        assert text_parts(seen[0].parts) == "fictional answer"
        assert channel.sent[0].target == first.message.ref
        (intent,) = [r for r in agent.ledger.rows("intent") if r["kind"] == "reply"]
        assert intent["parts"][0]["text"] == "fictional answer"
    finally:
        await finish(agent)


@pytest.mark.parametrize("selection", ["missing", "unknown", "embedded", "earlier"])
async def test_adopted_prewrite_uses_its_own_numbered_projection(tmp_path, selection):
    agent, channel, model = await timing_agent(tmp_path)
    try:
        agent.kernel.bus = agent.host.event_bus
        await enable(agent.host, "reply-form")
        seen = capture_drafts(agent)
        previous = group(agent, "fictional earlier", actor="peer")
        history(agent, previous)
        current = group(agent, "fictional current", mention=True)
        selections = {
            "missing": {"finish": "stop", "text": "fictional text"},
            "unknown": {"finish": "stop", "text": "[回复 #0]fictional text"},
            "embedded": {"finish": "stop", "text": "fictional[回复 #1] text[#5]"},
            "earlier": answer_to("fictional earlier", suffix="fictional text"),
        }
        model.turns.append(selections[selection])
        await agent.receive(current)
        await draft(agent, current).task
        await agent.clock.advance_and_drain(3)
        await agent.drain()
        assert len(model.requests) == 1 and len(seen) == 1
        assert text_parts(seen[0].parts) == text_parts(channel.sent[0].parts) == "fictional text"
        picked = selection == "earlier"
        assert seen[0].focus == (previous.message.ref if picked else current.message.ref)
        assert seen[0].interleaved == int(picked)
        assert channel.sent[0].target == (previous.message.ref if picked else None)
        assert any(row.get("prepared") for row in agent.ledger.rows("audit"))
        await agent.host.event_bus.drain()
        timing = agent.host.runtimes[agent.cid, "chat-timing"].plugin
        state = timing.group("test_group", agent.clock.monotonic())
        assert state.follow_up("member") == "partner" and state.follow_up("peer") == "others"
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "marker",
    [
        "[回复#{n}]",
        "[回复  #{n}]",
        "【回复 #{n}】",
        "[回复 ＃{n}]",
        "[回复：#{n}]",
        "【　回复 : ＃{n}　】",
        "[回复 #{n}]",
    ],
)
async def test_group_reply_marker_variants_select_only_at_start_and_stay_out_of_history(
    tmp_path, marker
):
    agent, channel, model = await timing_agent(tmp_path)
    try:
        await enable(agent.host, "reply-form")
        seen = capture_drafts(agent)
        earlier = group(agent, "fictional earlier", actor="peer")
        history(agent, earlier)
        for leading in (True, False):

            async def respond(request, token):
                mark = marker.format(n=label(request, "fictional earlier"))
                later = f"[回复 #{label(request, current_text)}]"
                text = f"{mark} {later} fictional first" if leading else f"fictional{mark} second"
                return ModelTurn(text=f" \n{text}[#2]", finish="stop", usage={})

            model.turns.append(respond)
            current_text = f"fictional current {leading}"
            current = group(agent, current_text, mention=True)
            await agent.receive(current)
            await draft(agent, current).task
            await agent.clock.advance_and_drain(3)
            await agent.drain()
            assert seen[-1].focus == (earlier.message.ref if leading else current.message.ref)
            assert channel.sent[-1].target == (earlier.message.ref if leading else None)
            assert text_parts(channel.sent[-1].parts) == (
                "fictional first" if leading else "fictional second"
            )

        last = group(agent, "fictional last", mention=True)
        await agent.receive(last)
        await draft(agent, last).task
        assert [
            text_parts(m.parts) for m in model.requests[-1].messages if m.role == "assistant"
        ] == [
            "fictional first",
            "fictional second",
        ]
    finally:
        await finish(agent)


def test_reply_markers_alone_produce_empty_text_and_only_first_can_select_focus():
    assert reply_references.parse_reply("\n【 ＃1 】 [回复：#2]  ", "original", {"2": "other"}) == (
        "",
        "original",
    )
    assert reply_references.parse_reply(" 【回复：＃2】 [#1]\n", "original", {"2": "other"}) == (
        "",
        "other",
    )


async def test_only_history_labels_fitting_both_budgets_can_be_selected(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        first = group(agent, "fictional omitted")
        history(agent, first)
        await agent.receive(group(agent, "fictional trigger", mention=True))
        await agent.drain()
        omitted = label(model.requests[0], "fictional omitted")
        agent.clock.advance(1)
        for n in range(10):
            history(agent, group(agent, f"fictional line {n} " + "x" * 120))
        agent.config["context"] = {
            "max_chars": 1000,
            "max_single_message_chars": 100,
            "history_step": 1,
        }
        seen = capture_drafts(agent)
        model.turns.append({"text": f"[回复 #{omitted}]fictional answer", "finish": "stop"})
        current = group(agent, "fictional current", mention=True)
        await agent.receive(current)
        await agent.drain()
        seen_history = [
            text_parts(m.parts)
            for m in model.requests[-1].messages
            if m.role == "user" and "fictional line" in text_parts(m.parts)
        ]
        assert len(seen_history) == 10 and all(len(text) == 100 for text in seen_history)
        assert all(
            "fictional omitted" not in text_parts(m.parts) for m in model.requests[-1].messages
        )
        # The window can reuse a number, but the old target must be unreachable.
        assert seen[0].focus != first.message.ref
    finally:
        await finish(agent)


async def test_hidden_rows_do_not_consume_window_numbers_and_reply_quotes_visible_target(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(reply_references, "LABEL_COUNT", 4)
    agent, _, model = await make_agent(
        tmp_path, changes={"context": {"max_messages": 3, "history_step": 1}}
    )
    try:
        seen = capture_drafts(agent)
        first = group(agent, "fictional original")
        history(agent, first)
        for _ in range(3):
            history(agent, group(agent, "fictional hidden"), reason="boundary_paused")
        newer = group(agent, "fictional next", mention=True)
        await agent.receive(newer)
        await agent.drain()
        agent.context = Context(agent)
        agent.clock.advance(1)
        model.turns.append({"finish": "stop", "text": "[回复 #2]fictional answer"})
        await agent.receive(group(agent, "fictional last", mention=True))
        await agent.drain()
        earlier, later = model.requests
        for request in (earlier, later):
            assert "fictional hidden" not in str(request.messages)
            assert label(request, "fictional original") == "1"
            assert label(request, "fictional next") == "2"
        assert label(later, "fictional last") == "3"
        assert seen[-1].focus == newer.message.ref and seen[-1].interleaved == 1
    finally:
        await finish(agent)


def test_wrapped_label_keeps_the_visible_target_when_a_history_line_does_not_fit(monkeypatch):
    monkeypatch.setattr(reply_references, "LABEL_COUNT", 3)
    refs = {}
    labels = reply_references.ReplyReferences(refs)
    conversation = Conversation(
        conversation_id="test_group", channel_id="fake", scene="public_group", kind="group"
    )
    rows = [
        dict(event_id=key, conversation_id="test_group", channel_id="fake", message=True)
        for key in ("shown", "batch_a", "batch_b", "omitted")
    ]
    labels.start(rows, conversation)
    labels.select([("shown", "a"), ("batch_a", "c"), ("batch_b", "d")])

    def line(key, **budget):
        ref = MessageRef(conversation_id="test_group", channel_id="fake", platform_message_id=key)
        return labels.line(key, ref, "fictional text", **budget)

    first, _ = line("shown")
    assert line("omitted", remaining=0) is None
    line("batch_a")
    line("batch_b")
    assert len(refs) == 3
    assert refs[LABEL.match(first)[1]].platform_message_id == "shown"


async def test_window_labels_realign_when_old_target_leaves_and_exclude_hidden(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(reply_references, "LABEL_COUNT", 3)
    agent, _, _ = await make_agent(tmp_path)
    try:
        hidden = group(agent, "fictional hidden")
        first = group(agent, "fictional first")
        history(agent, first)
        history(agent, hidden, state="received")
        history(agent, group(agent, "fictional hidden sibling"), reason="boundary_paused")
        later = group(agent, "fictional retained")
        history(agent, later)

        async def projection(item):
            refs = {}
            await agent.context.build(
                item.conversation, item.message.sender, [item], "", reply_refs=refs, main_reply=True
            )
            return {ref: number for number, ref in refs.items()}

        initial = await projection(later)
        assert initial == {first.message.ref: "1", later.message.ref: "2"}
        agent.ledger.ignore(hidden.event_id, "boundary_paused")
        agent.config["context"] = {"max_messages": 1, "history_step": 1}
        current = group(agent, "fictional latest")
        history(agent, current)
        after = await projection(current)
        assert after == {later.message.ref: "1", current.message.ref: "2"}
        agent.context = Context(agent)
        assert await projection(current) == after
    finally:
        await finish(agent)


async def test_overflow_keeps_old_text_and_only_latest_targets_across_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_references, "LABEL_COUNT", 3)
    agent, _, _ = await make_agent(tmp_path)
    try:
        items = []
        for i in range(6):
            item = group(agent, f"fictional overflow {i}")
            history(agent, item)
            items.append(item)
            agent.clock.advance(1)

        async def projection(current):
            refs = {}
            messages = await agent.context.build(
                current.conversation,
                current.message.sender,
                [current],
                "",
                reply_refs=refs,
                main_reply=True,
            )
            lines = [
                text_parts(m.parts)
                for m in messages
                if m.role == "user" and "fictional overflow" in text_parts(m.parts)
            ]
            by_key = {line.split("fictional overflow ")[1]: LABEL.match(line) for line in lines}
            return refs, {int(key): match[1] if match else None for key, match in by_key.items()}

        refs, labels = await projection(items[-1])
        assert set(labels) == set(range(6))
        assert [i for i in sorted(labels) if labels[i] is None] == [0, 1, 2]
        assert all(refs[labels[i]] == items[i].message.ref for i in (3, 4, 5))
        assert set(refs.values()) == {item.message.ref for item in items[3:]}
        assert reply_references.parse_reply(
            "[回复 #0]fictional answer", items[-1].message.ref, refs
        ) == ("fictional answer", items[-1].message.ref)
        agent.context = Context(agent)
        assert await projection(items[-1]) == (refs, labels)
        # Targeting an earlier group message keeps its place in the visible chronology.
        assert await projection(items[0]) == (refs, labels)
        last = group(agent, "fictional overflow 6")
        history(agent, last)
        later_refs, later = await projection(last)
        assert later[3] is None
        assert {later[i] for i in (4, 5, 6)} == {"1", "2", "3"}
        assert set(later_refs.values()) == {
            items[4].message.ref,
            items[5].message.ref,
            last.message.ref,
        }
    finally:
        await finish(agent)


def test_real_four_digit_limit_keeps_all_recent_labels_unique():
    capacity = 9999
    assert reply_references.LABEL_COUNT == capacity
    keys = [f"fictional-{i}" for i in range(capacity + 2)]
    conversation = Conversation(
        conversation_id="test_group", channel_id="fake", scene="public_group", kind="group"
    )
    rows = (
        dict(
            event_id=key,
            conversation_id="test_group",
            channel_id="fake",
            message=True,
            state="ignored",
        )
        for key in keys
    )
    labels = reply_references.ReplyReferences({})
    labels.start(rows, conversation)
    labels.select((key, i) for i, key in enumerate(keys[:-1]))
    initial = labels.numbers.copy()
    assert set(initial) == set(keys[1:-1])
    assert set(initial.values()) == set(range(1, capacity + 1))
    labels.select((key, i) for i, key in enumerate(keys))
    assert set(labels.numbers) == set(keys[2:])
    assert len(set(labels.numbers.values())) == capacity
    assert all(labels.numbers[key] == initial[key] for key in keys[2:-1])
    labels.select([(keys[0], 0), (keys[capacity], capacity)])
    assert labels.numbers == {keys[capacity]: 1}
    labels.select([(keys[0], capacity), (keys[capacity], 0)])
    assert labels.numbers == {keys[0]: 1}


async def test_rewrite_can_select_new_focus_before_each_shaping_and_check(tmp_path):
    agent, channel, model = await make_agent(tmp_path)
    try:
        await enable(agent.host, "reply-form")
        seen = capture_drafts(agent)
        earlier = group(agent, "fictional earlier")
        history(agent, earlier)
        current = group(agent, "fictional current", mention=True)
        model.turns.extend(
            [
                answer_to("fictional earlier", suffix="fictional_internal"),
                answer_to("fictional current", suffix="fictional safe[#" + "9" * 5 + "]"),
            ]
        )
        await agent.receive(current)
        await agent.drain()
        assert [(d.focus, d.interleaved, text_parts(d.parts)) for d in seen] == [
            (earlier.message.ref, 1, "fictional_internal"),
            (current.message.ref, 0, "fictional safe"),
        ]
        assert label(model.requests[0], "fictional earlier") == label(
            model.requests[1], "fictional earlier"
        )
        assert (
            channel.sent[0].target is None and text_parts(channel.sent[0].parts) == "fictional safe"
        )
    finally:
        await finish(agent)
