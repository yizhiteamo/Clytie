"""同一份配置同时用于校验和生成伴侣的转写提示词。"""

from collections.abc import Mapping


def transcription_hints(config):
    names = config.get("names", {})
    audio = config.get("audio", {})
    external = names.get("external") if isinstance(names, Mapping) else None
    words = [names.get("internal")] if isinstance(names, Mapping) else []
    if isinstance(external, Mapping):
        words.extend(name for scene, name in external.items() if not scene.startswith("x-"))
    extra = audio.get("hints") if isinstance(audio, Mapping) else None
    if isinstance(extra, (list, tuple)):
        words.extend(extra)

    unique = {}
    for word in words:
        if isinstance(word, str) and (trimmed := word.strip()):
            unique.setdefault(trimmed.casefold(), trimmed)
    return list(unique.values())
