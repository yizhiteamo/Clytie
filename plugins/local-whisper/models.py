"""检查手动安装的 CTranslate2 模型。"""

from pathlib import PureWindowsPath

from clytie.sdk import PluginUnavailable


def model_directory(data_dir, name):
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or PureWindowsPath(name).name != name
        or ":" in name
        or any(ord(char) < 32 for char in name)
    ):
        raise PluginUnavailable("invalid_model_name")
    root = data_dir.resolve()
    path = (root / "models" / name).resolve()
    if not path.is_relative_to(root / "models") or not path.is_dir():
        raise PluginUnavailable("model_missing")
    files = ("model.bin", "config.json", "tokenizer.json")
    vocabulary = ("vocabulary.txt", "vocabulary.json")

    def present(filename):
        file = path / filename
        return file.resolve().is_relative_to(path) and file.is_file() and file.stat().st_size > 0

    if not all(map(present, files)) or not any(map(present, vocabulary)):
        raise PluginUnavailable("model_incomplete")
    return path
