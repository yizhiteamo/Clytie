"""Panel declarations and GET responses cross the same host boundary as real plugins."""

import json
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession
from jsonschema import Draft202012Validator

from clytie.api.auth import APIError
from clytie.api.operations import companion_operation
from clytie.api.server import Server
from clytie.plugin_host.manifests import ManifestError, read_manifest
from clytie.sdk.types import WebuiPanelDeclaration
from clytie.supervisor.common import Audit

from .host_helpers import ROOT, SOURCE, enable, host, plugin
from .test_api_management import management

PID = "test-panel"
CID = "companion_a"
ASSET = "a" * 64
HTML = "<img src=x onerror=alert(1)>"
LONG = HTML + "纸" * 2100
AT = "2026-12-06T09:00:00+08:00"


def panel(kind, placement=None, key="notes"):
    item = dict(id=key, title="纸页", kind=kind, data_route=f"/plugins/{PID}/{key}")
    if placement is not None:
        item["placement"] = placement
    return item


def declarations(items):
    return dict(
        webui_panels=items,
        api_routes=[
            dict(method="GET", path=p["data_route"], handler="route", audit=False) for p in items
        ],
    )


@pytest.mark.parametrize(
    "placement,kind",
    [
        ("overview", "gallery"),
        ("overview", "text"),
        ("works", "schedule"),
        ("works", "kv"),
        ("other", "cards"),
        ("overview", "script"),
        (None, "gallery"),
        (None, "cards"),
        (None, "schedule"),
        ("plugin", "schedule"),
    ],
)
def test_manifest_rejects_invalid_placement(tmp_path, placement, kind):
    item = panel(kind, placement)
    with pytest.raises(ValueError):
        WebuiPanelDeclaration.model_validate(item)
    with pytest.raises(ManifestError) as exc:
        read_manifest(plugin(tmp_path, PID, contributes=declarations([item])), repo_root=ROOT)
    assert all(part in str(exc.value) for part in ("notes", placement or "plugin", kind))


def test_manifest_count_route_and_defaults(tmp_path):
    assert WebuiPanelDeclaration.model_validate(panel("kv")).placement == "plugin"
    items = [panel("cards", "works", str(n)) for n in range(5)]
    read_manifest(plugin(tmp_path, PID, contributes=declarations(items[:4])), repo_root=ROOT)
    with pytest.raises(ManifestError):
        read_manifest(plugin(tmp_path, PID, contributes=declarations(items)), repo_root=ROOT)
    with pytest.raises(ManifestError):
        read_manifest(
            plugin(tmp_path, PID, contributes={"webui_panels": [panel("kv")]}), repo_root=ROOT
        )


@pytest.fixture
async def web(tmp_path):
    items = [
        panel("gallery", "works", "z"),
        panel("cards", "works", "a"),
        panel("text"),
        panel("schedule", "overview", "day"),
    ]
    source = (
        SOURCE
        + """
    async def route(self, request):
        return {"status": 200, "json": self.payload}
"""
    )
    plugin(tmp_path, PID, source, contributes=declarations(items))
    h = host(tmp_path)
    runtime = SimpleNamespace(home=tmp_path, clock=h.clock, cid=CID, host=h)
    api = management(tmp_path)
    api.svc.rows[CID]["state"] = "running"

    async def transfer(cid, op, args):
        return await companion_operation(runtime, op, args)

    api.transfer = transfer
    server = Server(tmp_path, h.clock, api, Audit(tmp_path, h.clock), {"port": 0})
    try:
        live = await enable(h, PID)
        await server.start()
        async with ClientSession() as client:
            client.headers["Authorization"] = "Bearer " + server.auth.token
            root = f"http://127.0.0.1:{server.port}/api/v1/companions/{CID}"
            yield client, root, live.plugin, h
    finally:
        await server.close()
        await h.close()


async def test_panel_routes_keep_declaration_order_and_validate_before_ipc(web):
    client, root, backend, h = web
    async with client.get(root + "/panels") as r:
        assert r.status == 200
        items = (await r.json())["result"]
    schema = json.loads((ROOT / "schemas/api/panels.json").read_bytes())
    Draft202012Validator(schema).validate(items)
    assert [i["id"] for i in items] == ["z", "a", "notes", "day"]
    assert [i["placement"] for i in items] == ["works", "works", "plugin", "overview"]
    backend.payload = {"text": LONG * 550}
    async with client.get(root + items[2]["data_route"]) as r:
        assert r.status == 200
        assert (await r.json())["result"] == {"text": LONG[:2000]}
    backend.payload = {"items": [{"id": "bad", "title": "x", "image": "../other"}]}
    async with client.get(root + items[1]["data_route"]) as r:
        assert r.status == 502
        assert (await r.json())["error"]["code"] == "panel_invalid"
    await h.apply(h.plan_disable(CID, PID).plan_id)
    async with client.get(root + items[1]["data_route"]) as r:
        assert r.status == 404
        assert (await r.json())["error"]["code"] == "plugin_unavailable"


def test_panel_limits_and_plain_text():
    from clytie.api.panels import validate_panel

    data = {
        "kv": dict(items=[dict(label=LONG, value=LONG)] * 31),
        "text": dict(text=LONG),
        "table": dict(columns=[LONG] * 11, rows=[[LONG] * 11] * 101),
        "gallery": dict(
            items=[
                dict(
                    id="a",
                    title=LONG,
                    at=AT,
                    images=[ASSET] * 13,
                    meta=[LONG] * 5,
                    badges=[LONG] * 4,
                )
            ]
            * 51
        ),
        "cards": dict(
            items=[
                dict(
                    id="a",
                    title=LONG,
                    subtitle=LONG,
                    image=ASSET,
                    text=LONG,
                    chips=[LONG] * 9,
                    progress=dict(done=1, total=2),
                )
            ]
            * 101
        ),
        "schedule": dict(
            items=[dict(at="08:10", label=LONG, state="planned")] * 31,
            bands=[dict(start="09:00", end="23:00", label=LONG)] * 4,
            quotas=[dict(label=LONG, used=2, limit=3)] * 7,
        ),
    }
    schema = json.loads((ROOT / "schemas/api/panel_data.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    for kind, value in data.items():
        result = validate_panel(kind, value)
        Draft202012Validator({**schema, "$ref": "#/$defs/" + kind}).validate(result)
        assert HTML in json.dumps(result, ensure_ascii=False)
        data[kind] = result
    assert len(data["kv"]["items"]) == 30 and data["kv"]["items"][0]["value"] == LONG[:200]
    assert data["text"]["text"] == LONG[:2000]
    assert len(data["table"]["columns"]) == len(data["table"]["rows"][0]) == 10
    assert len(data["table"]["rows"]) == 100
    gallery = data["gallery"]["items"]
    assert len(gallery) == 50
    assert [len(gallery[0][k]) for k in ("images", "meta", "badges")] == [12, 4, 3]
    cards = data["cards"]["items"]
    assert len(cards) == 100 and len(cards[0]["chips"]) == 8 and cards[0]["text"] == LONG[:300]
    assert [len(data["schedule"][k]) for k in ("items", "bands", "quotas")] == [30, 3, 6]


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("text", {"text": 1}),
        ("kv", {"items": [{"label": "a"}]}),
        ("table", {"columns": ["a"], "rows": [[]]}),
        (
            "gallery",
            {
                "items": [
                    dict(
                        id="a",
                        title="x",
                        at="2026-02-31T09:00:00Z",
                        images=[ASSET],
                        meta=[],
                        badges=[],
                    )
                ]
            },
        ),
        ("cards", {"items": [dict(id="a", title="x", progress=dict(done=True))]}),
        ("schedule", dict(items=[dict(at="29:00", label="x", state="done")], bands=[], quotas=[])),
        ("schedule", dict(items=[], bands=[], quotas=[dict(label="x", used=-1)])),
        ("cards", {"items": [], "account": "unexpected"}),
    ],
)
def test_invalid_data(kind, payload):
    from clytie.api.panels import validate_panel

    with pytest.raises(APIError) as exc:
        validate_panel(kind, payload)
    assert (exc.value.code, exc.value.status) == ("panel_invalid", 502)


async def test_stopped_works_requests_do_not_open_storage(tmp_path, monkeypatch):
    import sqlite3

    api = management(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("stopped request touched the ledger or plugin")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(api, "transfer", forbidden)
    for suffix in ("feed/recent", "panels", "assets/<asset_id>", "plugins/<pid>/<subpath>"):
        with pytest.raises(APIError) as exc:
            await api.call(
                "/companions/<cid>/" + suffix,
                dict(cid=CID, asset_id=ASSET, pid=PID, subpath="day"),
                {},
                {},
                "GET",
            )
        expected = (
            (404, "plugin_unavailable")
            if suffix.startswith("plugins")
            else (409, "companion_not_running")
        )
        assert (exc.value.status, exc.value.code) == expected


async def test_recent_limit(tmp_path):
    api = management(tmp_path)
    api.svc.rows[CID]["state"] = "running"

    async def transfer(cid, op, args):
        assert cid == CID and op == "feed/recent"
        return args["limit"]

    api.transfer = transfer

    async def request(query):
        return await api.call("/companions/<cid>/feed/recent", {"cid": CID}, {}, query, "GET")

    assert await request({}) == 20
    for good in ("1", "20"):
        assert await request({"limit": good}) == int(good)
    for bad in ("0", "21", "-1", "x", "", "1.5"):
        with pytest.raises(APIError) as exc:
            await request({"limit": bad})
        assert (exc.value.code, exc.value.status) == ("invalid_request", 400)
