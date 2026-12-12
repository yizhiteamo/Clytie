"""Stable keys and configuration paths for the three model chains."""

from collections.abc import Mapping

ROUTES = {
    "chat": ("model", ("model",)),
    "attention": ("attention_model", ("attention", "judge", "model")),
    "recollect": ("recollect_model", ("memory", "recollect", "model")),
}


def bindings(config):
    for key, path in ROUTES.values():
        selection = config
        for part in path:
            selection = selection.get(part) if isinstance(selection, Mapping) else None
        if not isinstance(selection, Mapping):
            continue
        yield selection, key, path
        extra = selection.get("fallbacks", ())
        if isinstance(extra, (list, tuple)):
            for i, item in enumerate(extra):
                if isinstance(item, Mapping):
                    yield item, f"{key}:{i + 2}", (*path, "fallbacks", i)


def pointer(path):
    return "/" + "/".join(map(str, path))


def validate_binding(reader, file, path, key, pid, manifest, effective, seen):
    from packaging.specifiers import SpecifierSet

    base = key.partition(":")[0]
    if any(
        k.partition(":")[0] == base and item[:2] == (pid, effective) for k, item in seen.items()
    ):
        reader.issue(file, path, "distinct effective model binding", pid, code="duplicate_model")
    if base in seen:
        _, _, first_manifest = seen[base]

        def stable(m):
            return (SpecifierSet(m["requires"]["sdk"]) & SpecifierSet("<0.27")).is_unsatisfiable()

        if stable(first_manifest) and not stable(manifest):
            reader.issue(
                file,
                path + ("plugin",),
                "SDK >= 0.27 for callable_tools",
                pid,
                code="model_requires_callable_tools",
            )
    seen[key] = (pid, effective, manifest)


def model_routes(settings, manifests):
    """Public model fields only. Never load plugin code to describe a binding."""
    from . import thaw
    from .model_fields import model_fields

    result = {}
    for item, key, path in bindings(settings["config"]):
        base = key.partition(":")[0]
        purpose = next(p for p, (b, _) in ROUTES.items() if b == base)
        pid = item["plugin"]
        schema = thaw(manifests[pid]["config"])
        fields = model_fields(schema, thaw(settings[key]), prefix=(*path, "config"), layers=())
        chain = result.setdefault(purpose, dict(backends=[], last_success=None, changed_at=None))
        chain["backends"].append(
            dict(
                backend=key,
                plugin=pid,
                status="ok",
                fields=[
                    dict(label=f["label"], path=f["path"], value=f["value"], editable=False)
                    for f in fields
                ],
            )
        )
    if prefer := settings["config"].get("model_routing", {}).get("prefer"):
        if "chat" in result:
            result["chat"]["prefer"] = thaw(prefer)
    return result


def live_routes(configured, live):
    from . import thaw

    result = thaw(configured)
    for name, chain in result.items():
        view = live.get(name, {}) if isinstance(live, Mapping) else {}
        if not isinstance(view, Mapping):
            continue
        backends = view.get("backends", ())
        if not isinstance(backends, (list, tuple)):
            continue
        for target, current in zip(chain["backends"], backends):
            if not isinstance(current, Mapping) or any(
                target[k] != current.get(k) for k in ("backend", "plugin")
            ):
                continue
            if current.get("warnings"):
                target["warnings"] = thaw(current["warnings"])
            if current.get("status") in ("cooling", "disabled"):
                target.update(
                    {k: current[k] for k in ("status", "until", "reason") if k in current}
                )
        if name == "chat" and backends:
            chain["prefer"] = thaw(view.get("prefer", []))
        for key in ("last_success", "changed_at", "context_chars"):
            if key in view:
                chain[key] = view[key]
    return result
