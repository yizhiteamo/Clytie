"""B13b offline selection, local retention, comparisons and management transport."""

import argparse
import json
import math
from datetime import timedelta
from urllib.parse import urlencode

import pytest

from clytie.agent.image_context import ImageContext, Slot
from clytie.agent.prefix_trace import image_tokens
from clytie.api.cli import add_parser, execute
from clytie.api.prefix import compare, summarize
from clytie.api.server import Server
from clytie.config import load_home
from clytie.sdk.testing import MockClock
from clytie.sdk.types import ApiResponse, AssetRef
from clytie.supervisor.common import Audit

from .test_agent import event, finish, make_agent
from .test_agent_materials import tool_round
from .test_api_management import management
from .test_appearance_api import request
from .test_config import make_home, write_yaml
from .test_prompt_prefix import ordinary


def slot(i, rank=2, *, own=False, loaded=True):
    asset = AssetRef(asset_id=f"{i:064x}", media_type="image/png", size=1, origin="fixture")
    return Slot(
        (str(i), 0),
        str(i),
        rank,
        "ok" if loaded else "loading",
        asset if loaded else None,
        False,
        own,
    )


@pytest.mark.parametrize("step", [1, 10])
def test_aligned_images(step):
    images = ImageContext(30, step=step)
    items = [slot(i) for i in range(100)]
    for n in range(101):
        images.select_chat(items[:n])
        drop = max(0, math.ceil((n - 30) / step)) * step
        assert images.attached == {s.key for s in items[drop:n]}
    images.select_chat(items[-30:])
    assert images.attached == {s.key for s in items[-30:]}


def test_early_batch_exceeds_total_without_displacing_web_or_history():
    images = ImageContext(30, extra=1)
    chat = [slot(i, 0 if i < 9 else 1 if i == 9 else 2) for i in range(40)]
    web = slot(80)
    images.web_reads["read"] = [web]
    images.slots = {web.key: web}
    images.select_chat([*chat, chat[0], slot(51, own=True), slot(52, loaded=False)])
    assert images.attached == {s.key for s in chat + [web]}
    assert len(images.attached) > images.limit + images.extra
    assert image_tokens(1024, 1024, "high") == 1229
    assert image_tokens(6000, 6000, "high") == 3000


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("vision", "image_step", 0),
        ("vision", "image_step", 3),
        ("vision", "max_extra_images", 51),
        ("vision", "max_extra_images", -1),
        ("context", "prefix_trace_days", 31),
        ("context", "prefix_trace_days", -1),
    ],
)
def test_validation(tmp_path, section, key, value):
    home, root, _, config = make_home(tmp_path)
    config["vision"] = {"max_images": 2}
    config.setdefault(section, {})[key] = value
    write_yaml(home / "companions/companion_a/companion.yaml", config)
    assert any(e.pointer == f"/{section}/{key}" for e in load_home(home, repo_root=root).errors)


def line(key, kind="in", attached=0, placeholders=0):
    return dict(id=key, name=kind, hash=key, tokens=5, attached=attached, placeholders=placeholders)


def test_compare_categories_and_sizes():
    left = [line("a"), line("b"), line("c", "self")]
    for new, category, amount in [
        (left + [line("d")], "none", 0),
        (left[1:], "window", 10),
        ([left[0], left[2]], "removed", 5),
        ([left[0], line("d"), *left[1:]], "inserted", 15),
        ([left[0], dict(left[1], hash="x"), left[2]], "changed:in", 10),
        ([*left[:2], dict(left[2], hash="x")], "changed:self", 5),
        ([dict(left[0], hash="x", attached=1)], "image_other", 5),
    ]:
        assert compare(left, new) == (category, amount)
    assert compare([line("a", attached=1)], [dict(line("a", placeholders=1), hash="b")]) == (
        "image_step",
        5,
    )
    for name in ("config", "tools", "head:speech"):
        assert compare([line("x", name)], [line("y", name)]) == (name, 5)
    assert compare([line("a", "batch"), line("b", "state")], left) == ("none", 0)


def test_intervals_restarts_and_aliases():
    now = MockClock().now()

    def row(cid, minute, run="one", config="a", kind="group"):
        return now + timedelta(minutes=minute), dict(
            run=run,
            round=1,
            conversation=cid,
            kind=kind,
            segments=[line(config, "config")],
            cached_input_tokens=40,
            cache_write_input_tokens=10,
        )

    rows = [
        row("x", 0),
        row("x", 5, config="b"),
        row("x", 35),
        row("x", 66),
        row("x", 67, run="two"),
        row("y", 10),
        row("z", 10, kind="private"),
        row("registered", 12),
        row("dm", 17, kind="private"),
    ]
    result = summarize(rows, {"registered": "alias", "dm": "owner"}, now)
    assert {r["conversation"] for r in result} == {
        "owner",
        "alias",
        "group-1",
        "group-2",
        "private-1",
    }
    group = {(r["category"], r["interval"]): r for r in result if r["conversation"] == "group-1"}
    assert group["unpaired", "all"]["count"] == 3
    assert group["config", "all"]["percent"] == 40
    for interval in ("0-5", "5-30"):
        assert group["config", interval]["count"] == 1


def read_rows(folder):
    return [
        json.loads(line)
        for path in sorted(folder.glob("*.jsonl"))
        for line in path.read_text("utf8").splitlines()
    ]


async def test_trace_tool_rounds_privacy_retention_and_proactive(tmp_path):
    agent, _, model = await make_agent(tmp_path, tool_round("echo", {"text": "secret-tool"}))
    folder = agent.prefix_trace.directory / "logs/prefix"
    folder.mkdir(parents=True, exist_ok=True)
    today = agent.clock.now().date()
    old = folder / f"{today - timedelta(days=7)}.jsonl"
    keep = folder / f"{today - timedelta(days=6)}.jsonl"
    other = folder / "fixture.txt"
    for path in (old, keep, other):
        path.touch()
    try:
        await ordinary(
            agent,
            event(
                agent,
                "secret-body https://example.invalid/private",
                actor="fixture-nick",
                scene="public_group",
                mention=True,
            ),
        )
        assert not old.exists() and keep.exists() and other.exists()
        await ordinary(agent, event(agent, "secret-account"))
        await agent.submit("owner_private", topic="topic-secret", reason="test")
        await agent.drain()
        rows = read_rows(folder)
        assert len(rows) == len(model.requests) == 4
        assert [r["round"] for r in rows] == [1, 2, 1, 1]
        assert rows[-1]["purpose"] == "proactive"
        names = [s["name"] for s in rows[1]["segments"]]
        assert names[:4] == ["config", "tools", "callable", "head:behavior"]
        assert names[-2:] == ["tool_call", "tool_result"]
        assert {"head:persona_1", "head:floor", "head:speech", "batch", "state"} <= set(names)
        assert rows[0]["segments"][2]["prefix"] is False
        assert all(len(s["hash"]) == 16 for r in rows for s in r["segments"])
        raw = json.dumps(rows)
        for private in (
            "secret-body",
            "secret-tool",
            "fixture-nick",
            "https://",
            "secret-account",
            "topic-secret",
            "Fictional persona",
            "fictional-owner_private",
        ):
            assert private not in raw
        agent.config["context"] = {"prefix_trace_days": 0}
        await ordinary(agent, event(agent))
        assert read_rows(folder) == rows
    finally:
        await finish(agent)


async def test_failed_trace_does_not_interrupt_reply(tmp_path, monkeypatch):
    agent, channel, _ = await make_agent(tmp_path)

    def fail(*args):
        raise OSError

    monkeypatch.setattr(agent.prefix_trace, "write", fail)
    try:
        for _ in range(2):
            await ordinary(agent, event(agent))
        assert len(channel.sent) == 2
        assert str(agent.log.entries).count("prefix.write_failed") == 1
    finally:
        await finish(agent)


async def test_stopped_api_and_cli(tmp_path):
    home, _, _, _ = make_home(tmp_path)
    backend = management(home)
    api = Server(home, backend.clock, backend, Audit(home, backend.clock))
    api.port = 8765
    route = "/api/v1/companions/companion_a/diagnostics/prefix"
    assert (await request(api, "GET", route, bearer=False)).status == 401
    for hours in ("0", "169", "a", "1.5"):
        assert (await request(api, "GET", route + "?hours=" + hours)).status == 400
    folder = home / "companions/companion_a/logs/prefix"
    folder.mkdir(parents=True)
    stamp = backend.clock.now()
    row = dict(
        version=1,
        at=stamp.isoformat(),
        round=1,
        run="secret-run",
        trace="secret-trace",
        conversation="anonymous-id",
        kind="group",
        segments=[line("secret-hash")],
        cached_input_tokens=7,
        cache_write_input_tokens=4,
    )
    (folder / f"{stamp.date()}.jsonl").write_text(
        json.dumps(row) + "\n" + json.dumps(row) + "\n{", encoding="utf8"
    )
    response = await request(api, "GET", route + "?hours=168")
    assert "group-1" in str(response.json)
    assert all(
        v not in str(response.json)
        for v in ["secret-run", "secret-trace", "anonymous-id", "secret-hash"]
    )
    assert response.status == 200, response.json
    assert response.json["result"]["hours"] == 168

    class Transport:
        async def request(self, method, path, *, json=None, query=None):
            if path == "/api/v1/status":
                return ApiResponse(
                    status=200, json={"ok": True, "result": {"companions": {"companion_a": {}}}}
                )
            assert path == route
            return await request(api, method, path + "?" + urlencode(query))

    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(dest="command"))
    result = await execute(parser.parse_args(["cache", "report", "--hours", "168"]), Transport())
    assert result.json["result"] == response.json["result"]


def test_segments_localize_changes_and_ignore_callability(tmp_path):
    from types import SimpleNamespace

    from clytie.agent.context import message
    from clytie.agent.prefix_trace import PrefixTrace
    from clytie.agent.service import ReplyContext
    from clytie.sdk.types import ImagePart, TextPart

    trace = PrefixTrace(None, tmp_path)
    trace.sizes = lambda aid: (32, 32)
    images = ImageContext(3)
    images.head = [("behavior", "test")]
    images.lines = [("batch", "event", 1)]

    def build(text="a", photo=1, detail="high", allowed="one"):
        chat = message("user", text).model_copy(
            update={"parts": [TextPart(text=text), ImagePart(asset=slot(photo).asset)]}
        )
        source = [
            message("system", "test"),
            chat,
            message("user", "overflow"),
            message("system", "status"),
        ]
        snapshot = ReplyContext(source, images, {}, request_length=len(source))
        images.continuation = True
        req = SimpleNamespace(messages=source, tools=[], callable_tools=[allowed])
        return trace.segments(req, snapshot, {"image_detail": detail})

    first = build()
    assert first == build()

    def differences(rows):
        return [v["name"] for u, v in zip(first, rows) if u["hash"] != v["hash"]]

    assert differences(build("b")) == differences(build(photo=2)) == ["batch"]
    assert differences(build(detail="low")) == ["config", "batch"]
    assert differences(build(allowed="two")) == ["callable"]
    assert compare(first, build(allowed="two")) == ("none", 0)
    assert [v["name"] for v in first][-3:] == ["batch", "continuation", "state"]


async def test_attention_excluded_and_error_result_recorded(tmp_path):

    from .test_agent_judgment import FACTS
    from .test_model_outage import failure

    agent, _, model = await make_agent(
        tmp_path, {"finish": "stop", "text": "{}"}, failure("invalid_request")
    )
    try:
        item = event(agent, scene="public_group")
        await agent.judgments.decide(item.conversation, [item], FACTS)
        await ordinary(agent, event(agent))
        assert len(model.requests) == 2
        (row,) = read_rows(agent.prefix_trace.directory / "logs/prefix")
        assert row["trace"] == model.requests[-1].trace_id
        assert row["input_tokens"] is None
    finally:
        await finish(agent)
