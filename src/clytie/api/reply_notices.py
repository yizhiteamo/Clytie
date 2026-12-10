"""Local management projection of saved notices and their configured source."""

import yaml

from clytie.agent.persona import Persona
from clytie.agent.reply_notices import DEFAULT_TEXT, read_state
from clytie.config import load_home
from clytie.plugin_host.snapshots import atomic_read, contained

from .auth import APIError

ROOT = "/companions/<cid>/replies/notices"
GENERATE = ROOT + "/generate"


def view(home, cid):
    directory = contained(home, home / "companions" / cid)
    source = atomic_read(contained(directory, directory / "companion.yaml"))
    report = load_home(home, _companion_source=(cid, source))
    if cid not in report.plugin_configs:
        raise APIError("config_invalid", 409)
    explicit = yaml.safe_load(source).get("replies", {})
    settings = report.plugin_configs[cid]
    config = settings["config"]
    model = {"plugin": config["model"]["plugin"], "name": (settings["model"] or {}).get("model")}
    saved = read_state(directory)
    try:
        persona = Persona(directory / "persona", config)
    except (ValueError, KeyError, OSError):
        raise APIError("persona_unavailable", 409) from None
    fields = {
        "source": "custom",
        **{kind + "_private": text for kind, text in DEFAULT_TEXT.items()},
    }
    return {
        **{key: config.get("replies", {}).get(key, default) for key, default in fields.items()},
        "sources": {key: "companion" if key in explicit else "default" for key in fields},
        "candidates": saved.get("candidates", {kind: [] for kind in DEFAULT_TEXT}),
        "generated_at": saved.get("generated_at"),
        "persona_changed": bool(saved.get("generated_at"))
        and saved.get("persona_sha256") != persona.sha256,
        "model_changed": bool(saved.get("generated_at")) and saved.get("model") != model,
        "last_result": saved.get("last_result"),
    }
