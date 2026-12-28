"""B23a routing through the real reply loop with scripted, offline backends."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

from clytie.agent import background_model
from clytie.agent.routing import Call, Routing
from clytie.api import local_status
from clytie.api.auth import APIError
from clytie.api.model_page import models_view
from clytie.assets.store import _model_grant
from clytie.config import load_home
from clytie.memory.scheduler import RecollectionModel
from clytie.plugin_host import invocations
from clytie.sdk import CancelToken, PluginUnavailable, __version__
from clytie.sdk.testing.samples import sample_request
from clytie.sdk.types import ChatMessage, ImagePart, ModelTurn, Receipt
from clytie.supervisor.notifications import Notifications

from .host_helpers import enable, host, plugin
from .test_agent import ScriptModel, event, finish, make_agent
from .test_api_model_plans import CID, MODEL, apply, config_path, plan
from .test_api_model_plans import api as api
from .test_config import make_home, write_yaml
from .test_model_outage import audits, failure, reply
from .test_prefix_trace import read_rows


def binding(value, pid="route-test"):
    return {"plugin": pid, "config": {"variant": value}}


def manifest(home, pid="route-test", **changes):
    settings = dict(
        category="model",
        requires={"sdk": ">=0.27,<1.0"},
        contributes={"model": {"factory": "create_model"}},
        config={
            "type": "object",
            "properties": {"variant": MODEL, "shared": {"type": "string"}},
            "required": ["variant", "shared"],
            "additionalProperties": False,
        },
    )
    settings.update(changes)
    return plugin(
        home,
        pid,
        """from clytie.sdk.testing import FakeModel
class Plugin:
    async def start(self,ctx):
        self.ctx=ctx
    async def stop(self):
        pass
    def create_model(self):
        return FakeModel(self.ctx)
""",
        **settings,
    )


def settings(tmp_path, n=1):
    home, _, _, config = make_home(tmp_path)
    manifest(home)
    config["model"] = binding("first")
    config["model"]["config"]["shared"] = "common"
    config["model"]["fallbacks"] = [binding(str(i)) for i in range(n)]
    return home, config, home / "companions" / CID / "companion.yaml"


@pytest.mark.parametrize("n", [0, 1, 2])
async def test_bindings_configuration_and_start(tmp_path, n):
    home, config, path = settings(tmp_path, n)
    for section, sub in (("attention", "judge"), ("memory", "recollect")):
        config.setdefault(section, {}).setdefault(sub, {})["model"] = {
            **binding(section),
            "fallbacks": [binding(section + "2")],
        }
    write_yaml(path, config)
    report = load_home(home)
    assert report.valid, report.errors
    values = report.plugin_configs[CID]
    assert values["attention_model:2"]["shared"] == "common"
    assert values["recollect_model:2"]["variant"] == "memory2"
    if n:
        assert values["model:2"]["shared"] == "common"
    h = host(home)
    h.configure_report(report)
    try:
        await enable(h, "route-test")
        regs = h.registrations(CID, "model")
        assert len({id(r.implementation) for r in regs}) == 5 + n
        assert {r.key for r in regs} == {
            "model",
            "attention_model",
            "attention_model:2",
            "recollect_model",
            "recollect_model:2",
            *[f"model:{i + 2}" for i in range(n)],
        }
    finally:
        await h.close()


@pytest.mark.parametrize(
    "case,tail",
    [
        ("long", ""),
        ("nested", "/0/fallbacks"),
        ("duplicate", "/0"),
        ("bad_config", "/0/config/variant"),
        ("off", "/0/plugin"),
        ("wrong", "/0/plugin"),
        ("old", "/0/plugin"),
    ],
)
def test_binding_validation_paths(tmp_path, case, tail):
    home, config, path = settings(tmp_path)
    items = config["model"]["fallbacks"]
    if case == "long":
        items.extend([binding("b"), binding("c")])
    elif case == "nested":
        items[0]["fallbacks"] = []
    elif case == "duplicate":
        items[0]["config"] = {}
    elif case == "bad_config":
        items[0]["config"]["variant"] = False
    else:
        changes = {}
        if case == "wrong":
            changes["contributes"] = {}
        if case == "old":
            changes["requires"] = {"sdk": ">=0.26,<1.0"}
        manifest(home, "other-route", **changes)
        config["plugins"]["other-route"] = {"enabled": case != "off", "config": {"shared": "other"}}
        items[0]["plugin"] = "other-route"
    write_yaml(path, config)
    report = load_home(home)
    assert "/model/fallbacks" + tail in {e.pointer for e in report.errors}, report.errors


async def test_model_page_status_plan_and_private_fields(api):
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    config["model"]["fallbacks"] = [binding("second", "test-model")]
    write_yaml(path, config)
    item = {
        "backend": "model:2",
        "plugin": "test-model",
        "status": "disabled",
        "reason": "model.fallbacks[0]: supports_images",
    }
    status = {
        "chat": {
            "backends": [{"backend": "model", "plugin": "test-model", "status": "ok"}, item],
            "last_success": "model",
            "changed_at": None,
        }
    }
    page = models_view(api.home, CID, live=status)
    for row in page["rows"][:3]:
        [fallback] = row["fallbacks"]
        assert fallback["status"] == "disabled" and fallback["reason"] == item["reason"]
        assert fallback["fields"][0]["value"] == "second" and not fallback["fields"][0]["editable"]
    assert "fictional-private" not in json.dumps(page)
    run = api.home / "run"
    run.mkdir(exist_ok=True)
    (run / "health.json").write_text(json.dumps({"companions": {CID: {"model_routes": status}}}))
    route = local_status(api.home).companions[0]["model_routes"]["chat"]
    assert route["backends"][1]["reason"] == item["reason"] and route["last_success"] == "model"
    with pytest.raises(APIError) as bad:
        await plan(api, {"/model/config/variant": "second"})
    assert "/model/fallbacks/0" in str(bad.value.result)
    preview = await plan(api, {"/model/config/variant": "third"})
    assert "后备后端的能力在重启时复核" in preview["messages"]
    await apply(api, preview)
    assert yaml.safe_load(path.read_bytes())["model"]["fallbacks"] == config["model"]["fallbacks"]


@pytest.fixture
async def runtime(tmp_path):
    agent, channel, primary = await make_agent(
        tmp_path,
        changes={
            "memory": {"recollect": {"enabled": False}},
            "model_outage": {"retry_backoff_seconds": []},
        },
    )
    try:
        yield agent, channel, primary
    finally:
        agent.model_outage.stop()
        if agent.model_outage.worker:
            await agent.model_outage.worker
        await finish(agent)


def install(agent, *models, attention=False, recollect=False):
    cfg = agent.config
    cfg["model"]["fallbacks"] = [binding("test", f"spare-{i}") for i in range(len(models))]
    implementations = {f"model:{i + 2}": m for i, m in enumerate(models)}
    for name, sub, unit, impl in (
        ("attention", "judge", "attention_model", attention),
        ("memory", "recollect", "recollect_model", recollect),
    ):
        if impl:
            cfg.setdefault(name, {}).setdefault(sub, {})["model"] = binding(name, name)
            implementations[unit] = impl
    registrations = agent.host.registrations
    invoke = agent.host.invoke
    agent.host.registrations = lambda cid, point=None: (
        tuple(
            SimpleNamespace(key=k, plugin_id=pid, implementation=implementations[k])
            for entries in agent.routing.chains.values()
            for k, pid, _ in entries
            if k in implementations
        )
        if point == "model"
        else registrations(cid, point)
    )

    async def dispatch(cid, pid, point, key, *args, **options):
        if point == "model":
            return await getattr(implementations[key], options["method"])(*args)
        return await invoke(cid, pid, point, key, *args, **options)

    agent.host.invoke = dispatch
    agent.routing = Routing(agent)
    agent.routing.configure()


async def call(agent, **kwargs):
    return await agent.model_call("generate", sample_request(agent.clock), CancelToken(), **kwargs)


@pytest.mark.parametrize("reason", ["supports_tools", "supports_images", "agent_type"])
async def test_runtime_capability_skip_and_minimum(runtime, reason):
    agent, _, primary = runtime
    primary.turns.append(failure("invalid_request"))
    agent.features = agent.features.model_copy(update={"supports_images": True})
    bad, good = ScriptModel(), ScriptModel()
    good.features = lambda: agent.model.features().model_copy(
        update={"supports_images": True, "context_chars": 8000}
    )
    bad.features = lambda: good.features().model_copy(
        update={"context_chars": 100, reason: reason == "agent_type"}
    )
    install(agent, bad, good)
    assert agent.features.context_chars == 8000
    assert agent.routing.budget("attention", 10_000) == 8000
    assert (await call(agent)).finish == "stop"
    assert not bad.requests and len(good.requests) == 1
    chain = agent.routing.status()["chat"]
    assert chain["backends"][1]["reason"] == "model.fallbacks[0]: " + reason
    assert chain["last_success"] == "model:3" and chain["changed_at"]


@pytest.mark.parametrize(
    "code,seconds",
    [
        ("quota_exhausted", 1800),
        ("auth_invalid", 1800),
        ("unavailable", 300),
        ("invalid_request", 0),
        ("invalid_response", 0),
        ("novel_error", 0),
        ("transient", 0),
        ("rate_limited", 0),
    ],
)
async def test_cooldown_and_next_real_call(runtime, code, seconds):
    agent, _, primary = runtime
    spare = ScriptModel()
    install(agent, spare)
    primary.turns.append(failure(code))
    first = Call()
    assert (await call(agent, route=first)).finish == "stop"
    assert first.fields() == dict(
        backend="model:2", fallback_from=[dict(backend="model", code=code)]
    )
    if seconds:
        agent.clock.advance(seconds - 1)
        second = Call()
        await call(agent, route=second)
        assert second.skipped == [dict(backend="model", code="cooling")]
        agent.clock.advance(1)
    assert len(primary.requests) == 1
    await call(agent)
    assert len(primary.requests) == 2 and agent.routing.last["model"] == "model"


async def test_single_auth_and_all_cooling(runtime):
    agent, _, primary = runtime
    agent.config["model_routing"] = {"cooldown_seconds": {"auth_invalid": 9}}
    primary.turns.append(failure("auth_invalid"))
    await call(agent)
    assert (await call(agent)).error.code == agent.model_health == "auth_invalid"
    assert agent.routing.status()["chat"]["backends"][0]["reason"] == "auth_invalid"
    agent.clock.advance(9)
    assert len(primary.requests) == 1 and not agent.routing.blocked()
    assert (await call(agent)).finish == "stop" and agent.model_health == "ok"
    install(agent, ScriptModel(failure("unavailable")))
    primary.turns.append(failure("quota_exhausted"))
    assert (await call(agent)).error.code == "unavailable"
    assert (await call(agent)).error.code == "quota_exhausted"


def quota(agent, remaining):
    return dict(
        windows=[
            dict(
                name="test",
                remaining_ratio=remaining,
                resets_at=agent.clock.now() + timedelta(seconds=7),
            )
        ],
        source="fake",
        observed_at=agent.clock.now(),
    )


async def test_quota_reset_and_primary_protection(runtime):
    agent, _, primary = runtime
    spare = ScriptModel(dict(finish="stop", quota=quota(agent, 1)))
    install(agent, spare)
    primary.turns.append(dict(**failure("quota_exhausted"), quota=quota(agent, 0)))
    from unittest.mock import AsyncMock

    primary.quota = AsyncMock(return_value="unknown")
    spare.quota = AsyncMock(return_value="unknown")
    await agent.model_call("quota")
    primary.quota.assert_awaited_once_with()
    spare.quota.assert_not_awaited()
    assert (await call(agent)).finish == "stop" and agent.protection.active
    assert agent.routing.cooldown("model")[0] == agent.clock.now() + timedelta(seconds=7)
    agent.clock.advance(7)
    primary.turns.append(dict(finish="stop", quota=quota(agent, 1)))
    await call(agent)
    assert not agent.protection.active


@pytest.mark.parametrize("code", ["deadline", "cancelled"])
async def test_terminal_never_falls_back(runtime, code):
    agent, _, primary = runtime
    spare = ScriptModel()
    install(agent, spare)
    primary.turns.append(dict(finish=code))
    assert (await call(agent)).finish == code and not spare.requests


@pytest.mark.parametrize("other", ["unavailable", "quota_exhausted", "ok", "cancelled"])
async def test_b21_retry_then_fallback(runtime, other):
    agent, _, primary = runtime
    agent.config["model_outage"]["retry_backoff_seconds"] = [5, 15]
    primary.turns.extend([failure()] * 3)
    spare = ScriptModel()
    if other != "ok":
        spare.turns.append(dict(finish="cancelled") if other == "cancelled" else failure(other))
    install(agent, spare)
    trace = await agent.receive(event(agent))
    await agent.clock.drain(500)
    for delay, n in [(4, 1), (1, 2), (14, 2), (1, 3)]:
        await agent.clock.advance_and_drain(delay)
        assert len(primary.requests) == n
    await agent.drain()
    row = agent.ledger.get("record", trace)
    assert len(spare.requests) == 1
    assert [x["wait_seconds"] for x in audits(agent, "model.retry")] == [5, 15]
    assert [x["backend"] for x in audits(agent, "model.usage")] == ["model", "model", "model:2"]
    if other in ("ok", "cancelled"):
        assert row["exec_status"] == other
        assert not agent.model_outage.current
    else:
        assert row["error"]["code"] == "model_unreachable"
        assert agent.model_outage.status()["pending"] == 1
        assert agent.routing.cooldown("model:2")[1] == other


async def test_mixed_failure_and_cooling_first_retry(runtime):
    agent, _, primary = runtime
    spare = ScriptModel(failure(), failure(), failure())
    install(agent, spare)
    primary.turns.append(failure("auth_invalid"))
    agent.config["model_outage"]["retry_backoff_seconds"] = [5]
    assert (await reply(agent))["error"]["code"] == "model_error"
    assert not agent.model_outage.current and not audits(agent, "model.retry")
    trace = await agent.receive(event(agent))
    await agent.clock.drain(500)
    await agent.clock.advance_and_drain(5)
    await agent.drain()
    assert agent.ledger.get("record", trace)["error"]["code"] == "model_unreachable"
    assert len(primary.requests) == 1 and len(spare.requests) == 3
    assert len(audits(agent, "model.retry")) == 1


async def register_spare(agent, spare):
    # 委托的真实返回在宿主校验处确定，保留 invoke 和注册表。
    manifest(agent.host.home, "spare-0")
    agent.host.refresh()
    agent.config["model"]["fallbacks"] = [binding("test", "spare-0")]
    agent.host.unit_configs[agent.cid, "spare-0"] = [
        {"role": "model", "account": "model:2", "config": {"variant": "test", "shared": "common"}}
    ]
    await enable(agent.host, "spare-0", agent.cid)
    [unit] = [
        r.implementation for r in agent.host.registrations(agent.cid, "model") if r.key == "model:2"
    ]
    unit.features, unit.generate = spare.features, spare.generate
    agent.routing = Routing(agent)
    agent.routing.configure()


@pytest.mark.parametrize("outcome", ["expired", "raised", "synthetic", "received"])
async def test_task_usage_follows_last_real_backend(runtime, monkeypatch, outcome):
    from .test_agent_acceptance import ECHO

    agent, channel, primary = runtime
    notices = []
    agent.forward_model_route = notices.append

    async def fail(req, cancel):
        agent.clock.advance(1)
        if outcome == "synthetic":
            raise PluginUnavailable("unavailable")
        return ModelTurn(**failure("invalid_response"), usage={"input_tokens": 123})

    async def fallback(req, cancel):
        if outcome in {"raised", "synthetic"}:
            raise ValueError("fictional failure")
        agent.clock.advance(1)
        remaining = (req.budget.deadline - agent.clock.now()).total_seconds()
        asyncio.get_running_loop().call_soon(agent.clock.advance, remaining)
        return ModelTurn(text="fictional answer", finish="stop", usage={"input_tokens": 456})

    primary.turns.extend([ECHO, fail])
    spare = ScriptModel(fallback)
    await register_spare(agent, spare)
    dispatch = invocations.dispatch

    async def queued(host, unit, reg, point, args, method, *rest):
        if point == "model" and reg.key == "model:2" and outcome == "expired":
            agent.clock.advance((args[0].budget.deadline - agent.clock.now()).total_seconds())
        return await dispatch(host, unit, reg, point, args, method, *rest)

    monkeypatch.setattr(invocations, "dispatch", queued)
    row = await reply(agent)
    assert row["model_calls"] == len(primary.requests) == 2
    assert len(spare.requests) == int(outcome != "expired")
    assert not notices and not audits(agent, "model.route_changed")
    assert not audits(agent, "model.late_result")
    if outcome == "synthetic":
        [first] = audits(agent, "model.usage")
        assert first["finish"] == "tool_calls" and row["exec_status"] == "error"
        return
    _, last = audits(agent, "model.usage")
    assert last["timing"] == "on_time"
    if outcome == "received":
        assert (last["backend"], last["input_tokens"], last["duration_ms"]) == (
            "model:2",
            456,
            2000,
        )
        assert last["fallback_from"] == [dict(backend="model", code="invalid_response")]
    else:
        assert (last["backend"], last["input_tokens"], last["duration_ms"]) == ("model", 123, 1000)
        assert last["finish"] == "error" and not last["fallback_from"]
    if outcome != "raised":
        assert row["exec_status"] == "cancelled" and not channel.sent


async def test_tool_cursor_usage_and_prefix(runtime):
    agent, channel, primary = runtime

    def tool(n):
        return {
            "finish": "tool_calls",
            "tool_calls": [
                {"tool": "echo", "arguments": {"text": "fictional"}, "call_id": f"call_{n}"}
            ],
        }

    primary.turns.extend([tool(1), failure("invalid_response")])
    spare = ScriptModel(tool(2), dict(finish="stop", text="fictional done"))
    await register_spare(agent, spare)
    notices = []
    agent.forward_model_route = notices.append
    row = await reply(agent)
    assert row["exec_status"] == "ok"
    assert row["model_calls"] == 3
    assert len(channel.sent) == 1 and len(agent.ledger.rows("invocation")) == 2
    assert primary.requests[1] == spare.requests[0]
    assert len(primary.requests) == len(spare.requests) == 2
    assert sum(m.role == "tool" for m in spare.requests[-1].messages) == 2
    usage = audits(agent, "model.usage")
    assert [r["backend"] for r in usage] == ["model", "model:2", "model:2"]
    assert usage[1]["fallback_from"] == [dict(backend="model", code="invalid_response")]
    assert usage[0]["fallback_from"] == usage[2]["fallback_from"] == []
    assert [r["plugin"] for r in usage[1:]] == ["spare-0", "spare-0"]
    traces = read_rows(agent.prefix_trace.directory / "logs/prefix")
    assert [r["backend"] for r in traces] == ["model", "model:2", "model:2"]
    assert all(r["version"] == 1 for r in traces)
    assert "fictional" not in json.dumps(traces)
    assert "model_route" not in str(channel.sent)
    previous = agent.background.copy()
    await call(agent)
    await asyncio.gather(*(agent.background - previous))
    assert [n["direction"] for n in notices] == ["away", "back"]
    assert [x["to_backend"] for x in audits(agent, "model.route_changed")] == ["model:2", "model"]


@pytest.mark.parametrize("separate", [False, True])
async def test_purposes_recollection_single_usage(runtime, separate):
    from .test_agent_judgment import ANSWER, FACTS, group

    agent, _, primary = runtime
    answer = dict(finish="stop", text=json.dumps(ANSWER))
    judge, memory = ScriptModel(answer), ScriptModel()
    spare = ScriptModel()
    if not separate:
        primary.turns.extend([failure(), failure()])
        spare.turns.append(answer)
    install(
        agent, spare, attention=judge if separate else None, recollect=memory if separate else None
    )
    seen = group(agent, "fictional")
    assert (await agent.judgments.decide(seen.conversation, [seen], FACTS)).status == "ok"
    assert audits(agent, "model.usage")[-1]["backend"] == (
        "attention_model" if separate else "model:2"
    )
    before = len(audits(agent, "model.usage"))
    agent.model_outage.failed()
    result = await RecollectionModel(agent).generate(
        sample_request(agent.clock), CancelToken(), purpose="recollect"
    )
    assert result.finish == "stop" and not agent.model_outage.current
    [usage] = audits(agent, "memory.recollect_model")
    assert usage["backend"] == ("recollect_model" if separate else "model:2")
    assert len(usage["fallback_from"]) == int(not separate)
    assert len(audits(agent, "model.usage")) == before
    assert len(memory.requests) == len(judge.requests) == int(separate)
    assert not audits(agent, "model.retry")


async def test_plugin_and_background_route_and_images(runtime):
    agent, _, primary = runtime
    grants = []

    async def check(request, token):
        _, pid, images, _ = _model_grant.get()
        grants.append((pid, list(images)))
        return ModelTurn(finish="stop", text="ok", usage={})

    async def unavailable(request, token):
        await check(request, token)
        raise PluginUnavailable("unavailable")

    primary.turns.append(unavailable)
    spare = ScriptModel(check)
    install(agent, spare)
    messages = [
        ChatMessage(
            role="user",
            parts=[
                ImagePart(
                    asset={
                        "asset_id": "a" * 64,
                        "media_type": "image/png",
                        "size": 2,
                        "origin": "inbound",
                    }
                )
            ],
        )
    ]
    await background_model.generate(agent, messages, purpose="appearance")
    assert (
        grants == [("fake-model", ["a" * 64]), ("spare-0", ["a" * 64])]
        and _model_grant.get() is None
    )
    turn = await agent.plugin_models.generate(
        "test-tool", CancelToken(), sample_request(agent.clock), CancelToken(), purpose="test"
    )
    assert turn.finish == "stop"
    rows = audits(agent, "model.usage")
    assert [r["purpose"] for r in rows] == ["appearance", "plugin"]
    assert all(r["backend"] == "model:2" for r in rows)
    assert rows[1]["fallback_from"] == [dict(backend="model", code="cooling")]


async def test_route_notice_dedupe_mute_and_no_chat(runtime, tmp_path):
    agent, channel, primary = runtime
    install(agent, ScriptModel())
    sent = []

    async def notify(notice, token):
        sent.append(notice)
        return Receipt(intent_id="a" * 32, status="sent", at=agent.clock.now())

    n = Notifications(
        tmp_path, agent.clock, agent.log, None, [(SimpleNamespace(notify=notify), False)]
    )
    changes = []
    agent.forward_model_route = changes.append
    for _ in range(2):
        primary.turns.append(failure("invalid_request"))
        await call(agent)
        await call(agent)
    for c in changes:
        await n.model_route(CID, c)
    assert [notice.dedupe_key for notice in sent] == [
        f"model_route:{CID}:chat:{d}" for d in ("away", "back")
    ]
    assert len(changes) == 4 and not channel.sent
    agent.clock.advance(6 * 3600)
    n.mute.add("model_route")
    await n.model_route(CID, changes[0])
    assert len(sent) == 2
    n.mute.clear()
    await n.model_route(CID, changes[0])
    assert len(sent) == 3


def test_sdk_unavailable_contract():
    assert __version__ == "0.42.0"
    assert ModelTurn(usage={}, **failure("unavailable")).error.code == "unavailable"
    assert PluginUnavailable("unavailable").code == "unavailable"


async def test_plan_rechecks_sdk_without_loading_plugins(api):
    path = config_path(api)
    config = yaml.safe_load(path.read_bytes())
    config.setdefault("attention", {}).setdefault("judge", {})["model"] = {
        **binding("first", "test-model"),
        "fallbacks": [binding("extra", "test-model")],
    }
    config["plugins"]["test-model"] = {"enabled": True, "config": {}}
    write_yaml(path, config)
    for pid in ("test-model", "other-model"):
        folder = api.home / "plugins" / pid
        (folder / "plugin.py").write_text("raise RuntimeError('must not import')", encoding="utf8")
    manifest_path = api.home / "plugins/other-model/plugin.json"
    data = json.loads(manifest_path.read_bytes())
    data["requires"]["sdk"] = ">=0.27,<1.0"
    manifest_path.write_text(json.dumps(data), encoding="utf8")
    assert load_home(api.home).valid
    before = path.read_bytes()
    with pytest.raises(APIError) as bad:
        await plan(
            api,
            {
                "/attention/judge/model/plugin": "other-model",
                "/attention/judge/model/config/size": "small",
            },
        )
    assert "/attention/judge/model/fallbacks/0/plugin" in str(bad.value.result)
    assert path.read_bytes() == before


async def test_b21_both_backups_once_in_order(runtime):
    agent, _, primary = runtime
    primary.turns.extend([failure("rate_limited"), failure()])
    second, third = ScriptModel(failure("unavailable")), ScriptModel()
    install(agent, second, third)
    agent.config["model_outage"]["retry_backoff_seconds"] = [5]
    agent.model_outage.failed()
    trace = await agent.receive(event(agent))
    await agent.clock.drain(500)
    assert len(primary.requests) == 1 and not second.requests and not third.requests
    await agent.clock.advance_and_drain(5)
    await agent.drain()
    assert agent.ledger.get("record", trace)["exec_status"] == "ok"
    assert not agent.model_outage.current and len(primary.requests) == 2
    assert second.requests == third.requests == [primary.requests[1]]
    first, last = audits(agent, "model.usage")
    assert first["backend"] == "model" and last["backend"] == "model:3"
    assert last["fallback_from"] == [
        dict(backend="model", code="transient"),
        dict(backend="model:2", code="unavailable"),
    ]
    primary.turns.append(failure("invalid_response"))
    route = Call()
    await call(agent, route=route)
    assert route.skipped == [
        dict(backend="model", code="invalid_response"),
        dict(backend="model:2", code="cooling"),
    ]


async def test_fallback_cannot_select_using_failed_backends_read(runtime, monkeypatch):
    from clytie.agent.policy import text_parts

    from .test_agent_materials import ARTICLE, context_text, tool_round
    from .test_web_image_context import start_web_reader

    agent, channel, primary = runtime
    picture = await start_web_reader(agent, monkeypatch)
    agent.config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
    agent.features = agent.features.model_copy(update={"supports_images": True})
    observed = []

    async def interrupted(request, token):
        ref = next(p.asset for m in request.messages for p in m.parts if p.type == "image")
        observed.append(
            await agent.host.asset_store.bind(agent.cid, "fake-model").read(ref.asset_id)
        )
        raise PluginUnavailable("unavailable")

    primary.turns.extend([tool_round("read_url", {"url": ARTICLE["url"]}), interrupted])
    spare = ScriptModel(
        tool_round("core_share_web_images", {"numbers": [1]}),
        {"finish": "stop", "text": "text only"},
    )
    spare.features = lambda: agent.features
    install(agent, spare)
    await agent.receive(event(agent))
    await agent.drain()
    assert observed == [picture] and len(spare.requests) == 2
    assert "还未读到" in context_text(spare.requests[-1])
    assert [text_parts(m.parts) for m in channel.sent] == ["text only"]
    assert not any(row.get("web_images") for row in agent.ledger.rows("intent"))


@pytest.mark.parametrize(
    ("reason", "embedded"),
    [
        ("explicit_refusal", False),
        ("explicit_refusal", True),
        ("incomplete_response", False),
        ("transient", False),
    ],
)
async def test_web_selection_and_source_after_fallback(runtime, monkeypatch, reason, embedded):
    from clytie.agent.policy import text_parts

    from .test_agent_materials import ARTICLE, context_text, tool_round
    from .test_web_image_context import start_web_reader

    agent, channel, primary = runtime
    picture = await start_web_reader(agent, monkeypatch)
    agent.config["web_image_sharing"] = {"sources": [{"plugin": "web-tools", "tool": "read_url"}]}
    agent.features = agent.features.model_copy(update={"supports_images": True})
    url = "https://cdn.example/fixture.png"
    share = tool_round("core_share_web_images", {"numbers": [1]})
    refused = reason == "explicit_refusal"

    async def choose(request, token):
        ref = next(p.asset for m in request.messages for p in m.parts if p.type == "image")
        assert (
            await agent.host.asset_store.bind(agent.cid, "fake-model").read(ref.asset_id) == picture
        )
        return ModelTurn(usage={}, **share)

    code = "transient" if reason == "transient" else "incomplete_response"
    primary.turns.extend(
        [
            tool_round("read_url", {"url": ARTICLE["url"] if embedded else url}),
            choose,
            {"finish": "error", "error": {"code": code, "message": reason}},
        ]
    )
    spare = ScriptModel({"finish": "stop", "text": f"explanation {url}?token=fake"})
    if refused:
        spare.turns.appendleft(share)
    spare.features = lambda: agent.features
    install(agent, spare)
    await agent.receive(event(agent))
    await agent.drain()
    assert "已选择" in context_text(primary.requests[-1])
    sent = " ".join(text_parts(m.parts) for m in channel.sent)
    assert "explanation" in sent and "fake" not in sent
    photos = sum(p.type == "image" for m in channel.sent for p in m.parts)
    assert (url in sent, photos) == (not refused, int(not refused))
    if embedded:
        assert url not in repr(agent.ledger.rows("invocation"))
    assert {
        a["receipt"]["intent_id"]
        for a in agent.ledger.rows("attempt")
        if a["receipt"]["status"] == "sent"
    } == {m.intent_id for m in channel.sent}
    if refused:
        assert not any(i.get("web_images") for i in agent.ledger.rows("intent"))
        primary.turns.extend(
            [
                tool_round("core_view_image", {"numbers": [1]}),
                choose,
                {"finish": "stop", "text": ""},
            ]
        )
        await agent.receive(event(agent))
        await agent.drain()
        assert any(p.type == "image" for p in channel.sent[-1].parts)
