"""模型页的本地投影。只沿清单明确标注的公开字段读取值。"""

import yaml

from clytie.config import _default_config, _pointer, load_home, thaw
from clytie.config.model_fields import _MISSING, _at, model_fields
from clytie.config.permissions import (
    approved_permissions,
    can_transcribe,
    can_watch_video,
    pending_permissions,
)
from clytie.plugin_host.snapshots import atomic_read, contained, identifier

from .auth import APIError
from .plugin_details import configured, installed

GET = "/companions/<cid>/models"
MODELS_PLAN = "/companions/<cid>/config/models/plan"
REPLIES_PLAN = "/companions/<cid>/config/replies/plan"
_BINDINGS = (
    ("chat", "聊天", ("model",), "model"),
    ("attention", "轻量判断", ("attention", "judge", "model"), "attention_model"),
    ("recollect", "回想", ("memory", "recollect", "model"), "recollect_model"),
)


def models_view(home, cid, *, source=None, running=True, report=None, manifests=None, live=None):
    identifier(cid)
    if source is None:
        source = atomic_read(contained(home, home / "companions" / cid / "companion.yaml"))
    if report is None:
        report = load_home(home, _companion_source=(cid, source))
    if not report.valid or cid not in report.plugin_configs:
        raise APIError("config_invalid", 409)
    raw = yaml.safe_load(source)
    settings = thaw(report.plugin_configs[cid])
    config = settings["config"]
    if manifests is None:
        manifests = installed(home)
    instance_plugins = thaw(report.instance.get("plugins", {}))
    chat = config["model"]
    audio = config.get("audio", {}).get("transcriber")
    from clytie.config.model_bindings import live_routes

    configured_routes = next(x for x in report.companions if x["id"] == cid)["model_routes"]
    routes = live_routes(configured_routes, live)
    rows = []
    transcribers = []
    fetchers = []
    readers = []

    def layers_for(pid, schema):
        defaults, _ = _default_config(schema, manifests[pid].path)
        return [
            ("default", defaults),
            ("instance", instance_plugins.get(pid, {}).get("config", {})),
            ("companion", config.get("plugins", {}).get(pid, {}).get("config", {})),
        ]

    for kind, purpose, path, key in _BINDINGS:
        selection = _at(config, path)
        binding = selection or chat
        pid = binding["plugin"]
        fields = []
        if manifest := manifests.get(pid):
            schema = thaw(manifest.data["config"])
            layers = layers_for(pid, schema)
            if kind != "chat" and pid == chat["plugin"]:
                layers.append(("bound", chat.get("config", {})))
            layers.append(("bound", binding.get("config", {})))
            fields = model_fields(
                schema,
                settings[key if selection else "model"] or {},
                prefix=(*path, "config"),
                layers=layers,
                overrides=_at(raw, (*path, "config")),
            )
        rows.append(
            dict(
                kind=kind,
                fallbacks=routes.get(kind, routes["chat"])["backends"][1:],
                backend_warnings=routes.get(kind, routes["chat"])["backends"][0].get(
                    "warnings", []
                ),
                backend_status=routes.get(kind, routes["chat"])["backends"][0]["status"],
                purpose=purpose,
                path=_pointer(path),
                plugin_id=pid,
                fields=fields,
                follow_chat=kind != "chat" and selection is None,
                effect="restart_required" if running else "stopped",
                source="companion" if _at(raw, path, _MISSING) is not _MISSING else "default",
            )
        )

    for pid, manifest in sorted(manifests.items()):
        data = manifest.data
        enabled = configured(config, pid)
        is_transcriber = bool(data["contributes"].get("transcriber"))
        if "video_fetcher" in data["contributes"]:
            fetchers.append(dict(id=pid, name=data["name"], enabled=enabled))
        is_reader = bool(data["contributes"].get("video_reader"))
        if not enabled and not is_transcriber and not is_reader:
            continue
        schema = thaw(data["config"])
        prefix = ("plugins", pid, "config")
        fields = (
            model_fields(
                schema,
                settings["plugins"].get(pid, {}),
                prefix=prefix,
                layers=layers_for(pid, schema),
                overrides=_at(raw, prefix),
            )
            if enabled
            else []
        )
        effect = ("hot" if data.get("hot_reload") else "restart_required") if running else "stopped"
        for matches, choices, check, media in (
            (is_reader, readers, can_watch_video, "video"),
            (is_transcriber, transcribers, can_transcribe, "audio"),
        ):
            if not matches:
                continue
            setting = config.get("plugins", {}).get(pid, {})
            declared = set(data.get("permissions", ()))
            reason = None
            if not enabled:
                reason = "not_enabled"
            elif pending_permissions(setting, declared):
                reason = "permission_pending"
            elif not check(declared, approved_permissions(setting)):
                reason = f"{media}_upload_undeclared"
            choices.append(
                dict(
                    id=pid,
                    name=data["name"],
                    enabled=enabled,
                    reason=reason,
                    fields=fields,
                    effect=effect,
                )
            )
        if not (is_reader or is_transcriber) and enabled and not data["contributes"].get("model"):
            grouped = {}
            for field in fields:
                grouped.setdefault(field["purpose"], []).append(field)
            for purpose, group in grouped.items():
                rows.append(
                    dict(
                        kind="plugin",
                        purpose=purpose,
                        plugin_id=pid,
                        path=_pointer(prefix),
                        fields=group,
                        follow_chat=False,
                        effect=effect,
                    )
                )
    active = next((choice for choice in transcribers if choice["id"] == audio), None)
    rows.append(
        dict(
            kind="transcriber",
            purpose="转写",
            path="/audio/transcriber",
            plugin_id=audio,
            follow_chat=False,
            effect="restart_required" if running else "stopped",
            fields=active["fields"] if active else [],
            source="companion" if "transcriber" in raw.get("audio", {}) else "default",
        )
    )
    video = config.get("video", {})
    reader = video.get("reader")
    active = next((choice for choice in readers if choice["id"] == reader), None)
    rows.append(
        dict(
            kind="video_reader",
            purpose="看视频",
            path="/video/reader",
            plugin_id=reader,
            follow_chat=False,
            effect="restart_required" if running else "stopped",
            fields=active["fields"] if active else [],
            source="companion" if "reader" in raw.get("video", {}) else "default",
            fetcher=video.get("fetcher"),
            daily_minutes=video.get("daily_minutes", 120),
        )
    )
    for row in rows:
        row.setdefault("fallbacks", [])
    return {
        "rows": rows,
        "transcribers": transcribers,
        "video_fetchers": fetchers,
        "video_readers": readers,
        "chat_plugin": chat["plugin"],
    }
