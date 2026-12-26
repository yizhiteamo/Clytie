"""从清单装配扩展点；实现对象只在宿主内部保存。"""

import inspect
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from packaging.specifiers import SpecifierSet
from pydantic import TypeAdapter

from clytie.sdk import PluginUnavailable
from clytie.sdk.backup import BackupTicket, BackupView
from clytie.sdk.behavior import AttentionDirective, BeforeAttentionDirective
from clytie.sdk.types import (
    QUOTA_UNKNOWN,
    ChannelFeatures,
    ContextSection,
    DeliveryIntent,
    Denial,
    EventEnvelope,
    FetchedVideo,
    LinkVideoInfo,
    MemoryHit,
    ModelFeatures,
    ModelTurn,
    Plan,
    Receipt,
    ReplyDraft,
    ToolResult,
    Transcript,
    VideoInfo,
    VideoReading,
)


@dataclass(frozen=True)
class Registration:
    point: str
    key: str
    declaration: Any
    implementation: Any
    priority: int
    plugin_id: str


FACTORIES = {
    "backup.snapshot": {"prepare": True, "capture": True, "materialize": True, "release": True},
    "channel": {
        "connect": True,
        "close": True,
        "events": False,
        "send": True,
        "react": True,
        "features": False,
    },
    "model": {"generate": True, "features": False, "quota": True},
    "embedder": {"embed": True},
    "transcriber": {"transcribe": True},
    "video_fetcher": {"inspect": True, "fetch": True},
    "video_reader": {"probe": True, "read": True},
    "tool": {"idempotency_key": False, "prepare": True, "execute": True},
    "memory.retriever": {"search": True},
    "memory.reranker": {"rerank": True},
    "memory.importer": {"detect": False, "read": False},
    "memory.consolidator": {"run": True},
    "notifier": {"notify": True},
}


def requires_sdk_at_least(manifest, version):
    declared = SpecifierSet(manifest.data["requires"]["sdk"])
    return (declared & SpecifierSet(f"<{version}")).is_unsatisfiable()


def transcriber_options(manifest, language, max_seconds, cancel, hints=()):
    options = {"language": language, "max_seconds": max_seconds, "cancel": cancel}
    if requires_sdk_at_least(manifest, "0.26"):
        options["hints"] = list(hints)
    return options


def assemble(runtime, *, role=None, primary=True, scope="companion", tool_factory=None):
    manifest, plugin = runtime.manifest, runtime.plugin
    contributions = manifest.data["contributes"]
    registrations = []

    def add(point, key, declaration, factory=False):
        if tool_factory and point == "tool":
            member = partial(tool_factory, key)
        else:
            member = getattr(plugin, declaration["factory" if factory else "handler"])
        if not callable(member):
            raise TypeError("declared plugin member is not callable")
        if factory:
            implementation = member()
            if inspect.isawaitable(implementation):
                if inspect.iscoroutine(implementation):
                    implementation.close()
                raise TypeError("plugin factories must be synchronous")
            for name, asynchronous in FACTORIES[point].items():
                function = getattr(implementation, name, None)
                if not callable(function) or (
                    asynchronous and not inspect.iscoroutinefunction(function)
                ):
                    raise TypeError("factory object does not implement its SDK protocol")
            if point == "backup.snapshot":
                for name, count in (
                    ("prepare", 2),
                    ("capture", 3),
                    ("materialize", 3),
                    ("release", 1),
                ):
                    inspect.signature(getattr(implementation, name)).bind(*([None] * count))
            if point == "memory.importer" and inspect.iscoroutinefunction(implementation.detect):
                raise TypeError("importer detect must be synchronous")
            if point in {"model", "channel"}:
                cls = ModelFeatures if point == "model" else ChannelFeatures
                try:
                    features = implementation.features()
                except PluginUnavailable:
                    # Keep the registration so routing can distinguish primary from fallback.
                    if point != "model":
                        raise
                else:
                    if not isinstance(features, cls):
                        raise TypeError("features must return its SDK type")
            if point == "embedder" and implementation.dimension != declaration["dimension"]:
                raise ValueError("embedder dimension does not match manifest")
            if point == "video_fetcher":
                inspect.signature(implementation.inspect).bind("", cancel=None)
                inspect.signature(implementation.fetch).bind(
                    "", directory=None, max_seconds=1, max_bytes=1, cancel=None
                )
            if point == "video_reader":
                inspect.signature(implementation.probe).bind(None, cancel=None)
                inspect.signature(implementation.read).bind(
                    None, question="", max_seconds=1, cancel=None
                )
            if point == "transcriber":
                inspect.signature(implementation.transcribe).bind(
                    None, **transcriber_options(manifest, None, 60, None)
                )
        else:
            if not inspect.iscoroutinefunction(member):
                raise TypeError("plugin handlers must be asynchronous")
            implementation = member
        registrations.append(
            Registration(point, key, declaration, implementation, runtime.priority, manifest.id)
        )

    for point in (
        "channel",
        "model",
        "embedder",
        "transcriber",
        "video_reader",
        "video_fetcher",
        "notifier",
    ):
        if point not in contributions or (scope == "instance" and point != "notifier"):
            continue
        if point in {"channel", "model"} and role is not None and role != point:
            continue
        if point not in {"channel", "model"} and not primary:
            continue
        add(
            point,
            runtime.account_ref if point in {"channel", "model"} and runtime.account_ref else point,
            contributions[point],
            True,
        )
    if not primary or scope == "instance":
        return tuple(registrations)
    for declaration in contributions.get("tools", ()):
        add("tool", declaration["name"], declaration, True)
    for name, declaration in contributions.get("memory", {}).items():
        if not name.startswith("x-"):
            add("memory." + name, name, declaration, True)
    if "snapshot" in contributions.get("backup", {}):
        add("backup.snapshot", "snapshot", contributions["backup"]["snapshot"], True)
    for phase, declaration in contributions.get("behavior", {}).items():
        if not phase.startswith("x-"):
            add("behavior." + phase, phase, declaration)
    if "context_section" in contributions:
        add("context_section", "context_section", contributions["context_section"])
    for field, point, key in (
        ("schedule", "schedule", "id"),
        ("services", "service", "name"),
        ("cli_commands", "cli_command", "name"),
    ):
        for declaration in contributions.get(field, ()):
            add(point, declaration[key], declaration)
    events = contributions.get("events", {})
    if events.get("subscribe"):
        add("event_subscriber", "events", events)
    for field, point, key in (
        ("api_routes", "api_route", "path"),
        ("webui_panels", "webui_panel", "id"),
    ):
        for declaration in contributions.get(field, ()):
            if field == "api_routes":
                member = getattr(plugin, declaration["handler"])
                if not inspect.iscoroutinefunction(member):
                    raise TypeError("API route handler must be asynchronous")
            registrations.append(
                Registration(
                    point,
                    declaration[key],
                    declaration,
                    member if field == "api_routes" else None,
                    runtime.priority,
                    manifest.id,
                )
            )
    # config 是声明式扩展点，不执行代码。
    registrations.append(
        Registration(
            "config", "config", manifest.data["config"], None, runtime.priority, manifest.id
        )
    )
    keys = [(r.point, r.key) for r in registrations]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate contribution identifier")
    return tuple(registrations)


def validate_result(point, method, result):
    models = {
        ("backup.snapshot", "prepare"): BackupTicket,
        ("backup.snapshot", "capture"): BackupView,
        ("model", "generate"): ModelTurn,
        ("transcriber", "transcribe"): Transcript,
        ("video_fetcher", "inspect"): LinkVideoInfo,
        ("video_fetcher", "fetch"): FetchedVideo,
        ("video_reader", "probe"): VideoInfo,
        ("video_reader", "read"): VideoReading,
        ("channel", "send"): Receipt,
        ("channel", "react"): Receipt,
        ("notifier", "notify"): Receipt,
        ("channel", "features"): ChannelFeatures,
        ("model", "features"): ModelFeatures,
        ("tool", "execute"): ToolResult,
    }
    if (point, method) in models:
        cls = models[point, method]
        if not isinstance(result, cls):
            raise TypeError("plugin returned an invalid SDK type")
    if point == "backup.snapshot" and method in {"materialize", "release"} and result is not None:
        raise TypeError("backup materialize and release must return None")
    if point == "tool" and method == "prepare" and not isinstance(result, (Plan, Denial)):
        raise TypeError("prepare must return Plan or Denial")
    if point == "tool" and method == "idempotency_key" and not isinstance(result, str):
        raise TypeError("idempotency key must be a string")
    if point == "memory.importer" and method == "detect" and not isinstance(result, bool):
        raise TypeError("detect must return bool")
    if point == "model" and method == "quota":
        from clytie.sdk.types import QuotaSnapshot

        if result != QUOTA_UNKNOWN and not isinstance(result, QuotaSnapshot):
            raise TypeError("quota must be a snapshot or QUOTA_UNKNOWN")
    if point in {"memory.retriever", "memory.consolidator"}:
        from clytie.sdk.types import RecollectItem

        cls = MemoryHit if point == "memory.retriever" else RecollectItem
        if not isinstance(result, list) or not all(isinstance(r, cls) for r in result):
            raise TypeError("invalid memory extension result")
    if point == "channel" and method == "events":
        if not all(isinstance(item, EventEnvelope) for item in result):
            raise TypeError("invalid inbound event")
    if point == "memory.importer" and method == "read":
        # 宿主已经在取消/超时边界内消费 SDK 的异步迭代器；这里只校验收集结果。
        from clytie.sdk.types import ImportCandidate

        if not isinstance(result, list) or not all(isinstance(r, ImportCandidate) for r in result):
            raise TypeError("invalid importer record")
    if point == "memory.reranker":
        if not isinstance(result, list) or not all(
            isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(score)
            for score in result
        ):
            raise TypeError("invalid reranker scores")
    if point == "service":
        if not isinstance(result, Mapping):
            raise TypeError("service must return a JSON object")
        json.dumps(dict(result), allow_nan=False)
    if point == "embedder":
        if not isinstance(result, list) or not all(
            isinstance(row, list) and all(isinstance(x, float) and math.isfinite(x) for x in row)
            for row in result
        ):
            raise TypeError("invalid embedding vectors")
    if point == "behavior.before_send" and result is not None:
        if not isinstance(result, list) or not all(isinstance(r, DeliveryIntent) for r in result):
            raise TypeError("before_send must return delivery intents")
    if (
        point
        in {"behavior.message_received", "behavior.task_completed", "schedule", "event_subscriber"}
        and result is not None
    ):
        raise TypeError("observer must return None")
    if point == "cli_command" and (not isinstance(result, int) or isinstance(result, bool)):
        raise TypeError("CLI handler must return exit code")
    if point == "behavior.before_attention" and result is not None:
        result = TypeAdapter(BeforeAttentionDirective).validate_python(result)
    elif point == "behavior.attention" and result is not None:
        result = TypeAdapter(AttentionDirective).validate_python(result)
    elif (
        point == "behavior.after_generation"
        and result is not None
        and not isinstance(result, ReplyDraft)
    ):
        raise TypeError("after_generation must return ReplyDraft")
    elif (
        point == "context_section" and result is not None and not isinstance(result, ContextSection)
    ):
        raise TypeError("context contributor must return ContextSection")
    return result
