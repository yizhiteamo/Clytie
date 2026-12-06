"""B16: compare the approved wording and inspect requests captured by the fake model."""

from pathlib import Path

import pytest

from clytie.agent.persona import RELATIONSHIP, RULES, SPEECH_STYLE
from clytie.agent.policy import text_parts
from clytie.config import load_home

from .test_agent import event, finish, make_agent
from .test_agent_acceptance import ECHO
from .test_agent_judgment import FACTS, group
from .test_agent_prewrite import draft, timing_agent
from .test_config import make_home, write_yaml
from .test_prompt_prefix import ordinary


def approved(section):
    path = Path(__file__).resolve().parents[1] / "docs/architecture/speech-style-spec.md"
    section_text = path.read_text(encoding="utf-8").split(f"### {section} ", 1)[1]
    return section_text.split("```text\n", 1)[1].split("\n```", 1)[0]


def test_both_rules_match_spec_verbatim():
    assert SPEECH_STYLE == approved("3.1")
    assert RULES.endswith(approved("4.1"))


@pytest.mark.parametrize("scene", ["owner_private", "public_group"])
async def test_reply_prefix_order_switch_and_stability(tmp_path, scene):
    fixed = []
    for mode in ("default", "enabled", "disabled"):
        changes = {} if mode == "default" else {"speech": {"casual": mode == "enabled"}}
        agent, _, model = await make_agent(tmp_path / mode, changes=changes)
        try:
            for text in ("first fictional message", "second fictional message"):
                await ordinary(
                    agent, event(agent, text, scene=scene, mention=scene == "public_group")
                )
            first, second = (request.messages[0] for request in model.requests)
            assert first == second and first.role == "system" and first.cache_breakpoint
            fixed.append(text_parts(first.parts))
        finally:
            await finish(agent)
    default, enabled, disabled = fixed
    assert enabled == default
    wording = (
        "有几分把握就说几分：先说查到的、看到的；没准信的地方用平常话顺口带一句，"
        "换着说法，不用每次单独强调；闲聊和玩梗时不必加保留。"
    )
    lines = default.splitlines()
    previous = next(i for i, line in enumerate(lines) if line.startswith("对方说的事你不熟"))
    assert lines[previous + 1] == wording
    assert wording not in disabled
    assert default.startswith(RULES + "\n" + SPEECH_STYLE + "\n")
    if scene == "public_group":
        assert SPEECH_STYLE + "\n" + RELATIONSHIP in default
    assert disabled == default.replace(SPEECH_STYLE + "\n", "", 1)
    assert approved("4.1") in disabled


async def test_prewrite_uses_speech_style(tmp_path):
    agent, _, model = await timing_agent(tmp_path)
    incoming = event(agent, role="member", scene="public_group", mention=True)
    try:
        await agent.receive(incoming)
        await draft(agent, incoming).task
        (request,) = model.requests
        assert SPEECH_STYLE in text_parts(request.messages[0].parts)
    finally:
        await finish(agent)


@pytest.mark.parametrize("proactive", [False, True], ids=["task-result", "proactive-task-result"])
async def test_speech_style_in_initial_and_task_result_requests(tmp_path, proactive):
    agent, channel, model = await make_agent(
        tmp_path, ECHO, changes={"proactive": {"tools": {"echo": {"daily": 1}}}}
    )
    try:
        if proactive:
            submitted = await agent.submit(
                "owner_private", topic="fictional", reason="festival", tools=True
            )
            assert submitted.status == "accepted"
            trace = submitted.trace_id
        else:
            trace = await agent.receive(event(agent))
        await agent.drain()
        first, result = model.requests
        assert result.messages[-1].role == "tool" and result.messages[0] == first.messages[0]
        assert SPEECH_STYLE in text_parts(first.messages[0].parts)
        assert agent.ledger.get("record", trace)["delivery_status"] == "sent" and channel.sent
    finally:
        await finish(agent)


async def test_attention_and_recheck_exclude_speech_rules(tmp_path):
    agent, _, model = await make_agent(tmp_path)
    try:
        incoming = group(agent, "fictional question")
        await agent.judgments.decide(incoming.conversation, [incoming], FACTS)
        await agent.judgments.recheck(incoming.conversation, [incoming], "fictional draft")
        assert len(model.requests) == 2
        for request in model.requests:
            for msg in request.messages:
                assert SPEECH_STYLE not in text_parts(msg.parts)
                assert approved("4.1") not in text_parts(msg.parts)
    finally:
        await finish(agent)


@pytest.mark.parametrize(
    "speech, expected",
    [(None, True), ({}, True), ({"casual": True}, True), ({"casual": False}, False)],
)
def test_speech_config_default_and_booleans(tmp_path, speech, expected):
    home, repo, _, companion = make_home(tmp_path)
    if speech is not None:
        companion["speech"] = speech
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    report = load_home(home, repo_root=repo)
    assert report.valid, report.errors
    assert report.plugin_configs["companion_a"]["config"]["speech"]["casual"] is expected


@pytest.mark.parametrize(
    "speech", [{"casual": v} for v in (None, 0, 1, "false", [], {})] + [{"unexpected": True}]
)
def test_speech_config_rejects_invalid_values_and_unknown_fields(tmp_path, speech):
    home, repo, _, companion = make_home(tmp_path)
    companion["speech"] = speech
    write_yaml(home / "companions/companion_a/companion.yaml", companion)
    errors = load_home(home, repo_root=repo).errors
    assert any(e.pointer == "/speech/" + next(iter(speech)) for e in errors)
