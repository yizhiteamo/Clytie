"""One fictional stateless worker, installed alongside the original echo control."""

import json
from contextlib import asynccontextmanager

import yaml

from clytie.plugin_host import PluginHost

from .host_helpers import ROOT, enable, host, plugin
from .test_config import write_yaml
from .test_storage_agent_lifecycle import echo_home
from .test_task_ack import tool_turn

PACKAGE = "sample-tool"
TOOL = "sample"
SOURCE = """
from clytie.sdk.types import Plan, ToolResult

class Plugin:
    async def start(self, ctx):
        self.ctx = ctx

    async def stop(self):
        self.ctx = None

    def create_sample(self):
        return self

    def idempotency_key(self, call, inv):
        return f"{inv.trace_id}:{call.call_id}"

    async def prepare(self, call, inv):
        return Plan(summary="sample", heavy=False,
                    data={"id": call.call_id, "text": call.arguments["text"]})

    async def execute(self, plan, inv, cancel):
        if plan.data["text"] == "wait":
            await self.ctx.clock.sleep(1)
        elif plan.data["text"] == "long":
            await self.ctx.clock.sleep(3600)
        cancel.raise_if_cancelled()
        return ToolResult(call_id=plan.data["id"], status="ok",
                          content="VERSION:" + plan.data["text"], data={})
"""


def install(home, version="1.0.0"):
    manifest = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())
    manifest.update(id=PACKAGE, name=PACKAGE, version=version, backup={"mode": "stateless"})
    manifest["contributes"]["tools"][0].update(name=TOOL, factory="create_sample")
    return plugin(home, PACKAGE, SOURCE.replace("VERSION", version), **manifest).parent


def stage(directory, version="2.0.0"):
    path = directory / "plugin.json"
    manifest = json.loads(path.read_bytes())
    manifest["version"] = version
    path.write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "plugin.py").write_text(SOURCE.replace("VERSION", version), encoding="utf-8")


def recorded(h):
    path = h.home / "companions" / "companion_a" / "plugin-versions.json"
    return json.loads(path.read_bytes())


def lifecycle(h):
    return [e.name for e in h.events if e.payload.get("plugin_id") == PACKAGE]


def select(monkeypatch):
    monkeypatch.setattr(PluginHost, "_offline_tools", frozenset({PACKAGE, "echo-tool"}))
    monkeypatch.setattr(PluginHost, "_update_target", PACKAGE)


@asynccontextmanager
async def running(tmp_path, monkeypatch, *, source=None, clock=None):
    select(monkeypatch)
    directory = install(tmp_path)
    if source is not None:
        (directory / "plugin.py").write_text(source, encoding="utf-8")
    h = host(tmp_path, clock=clock)
    try:
        runtime = await enable(h, PACKAGE)
        yield h, runtime.plugin, directory
    finally:
        await h.close()


def runtime_home(tmp_path):
    home = echo_home(tmp_path)
    install(home)
    path = home / "companions/companion_a/companion.yaml"
    config = yaml.safe_load(path.read_bytes())
    config["plugins"][PACKAGE] = {"enabled": True, "config": {}}
    write_yaml(path, config)
    return home


def turn(text="ok", call_id="sample_call"):
    value = tool_turn("", call_id=call_id, arguments={"text": text})
    value["tool_calls"][0]["tool"] = TOOL
    return value
