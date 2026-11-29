import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from clytie.sdk import PluginUnavailable


def module(name):
    file = Path(__file__).parents[1] / (name + ".py")
    spec = importlib.util.spec_from_file_location("test_whisper_" + name, file)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def decode(source, *, sampling_rate):
    assert sampling_rate == 16_000
    return source.read()


class ModelShape:
    model = SimpleNamespace(n_mels=80)
    feature_extractor = SimpleNamespace(mel_filters=SimpleNamespace(shape=(80, 201)))


def test_model_path_validation_and_local_loading(tmp_path):
    validate = module("models").model_directory
    for name in ("../other", "a/b", ".", ""):
        with pytest.raises(PluginUnavailable) as invalid:
            validate(tmp_path, name)
        assert invalid.value.code == "invalid_model_name"
    with pytest.raises(PluginUnavailable) as missing:
        validate(tmp_path, "test-model")
    assert missing.value.code == "model_missing"
    directory = tmp_path / "models" / "test-model"
    directory.mkdir(parents=True)
    for filename in ("model.bin", "config.json", "vocabulary.json"):
        (directory / filename).write_bytes(b"fixture")
    with pytest.raises(PluginUnavailable) as incomplete:
        validate(tmp_path, "test-model")
    assert incomplete.value.code == "model_incomplete"
    (directory / "tokenizer.json").write_bytes(b"fixture")
    assert validate(tmp_path, "test-model") == directory

    def constructor(path, **kwargs):
        assert path == str(directory)
        assert kwargs == {"device": "cpu", "compute_type": "int8", "local_files_only": True}
        return ModelShape()

    assert module("worker").load_model(constructor, directory, "cpu", "int8") is not None


@pytest.mark.parametrize("language,detected", [(None, "zh"), (None, "en"), ("zh", "zh")])
@pytest.mark.parametrize("silence", [False, True])
def test_worker_filters_noise_preserves_words_and_language(language, detected, silence):
    worker = module("worker")
    marker = "fictional phrase"

    class Model:
        model = SimpleNamespace(is_multilingual=True)

        def detect_language(self, *, audio):
            assert language is None and audio == b"sample"
            return (detected, 1, [])

        def transcribe(self, samples, **options):
            assert samples == b"sample"
            assert options["language"] == detected
            assert options["vad_filter"] and not options["condition_on_previous_text"]
            assert options["initial_prompt"] == (
                worker.CHINESE_PROMPT if detected == "zh" else None
            )
            segments = [SimpleNamespace(text="fictional noise", no_speech_prob=0.99)]
            if not silence:
                segments.append(SimpleNamespace(text=marker, no_speech_prob=0.1))
            return iter(segments), SimpleNamespace(duration=2.5, language=detected)

    result = worker.transcribe(Model(), decode, b"sample", language, 60)
    assert result == {
        "text": "" if silence else marker,
        "duration_s": 2.5,
        "language": detected,
        "no_speech": silence,
    }


def test_worker_reports_missing_dependency_before_request(monkeypatch):
    monkeypatch.setitem(sys.modules, "ctranslate2", None)
    output = io.BytesIO()
    module("worker").serve(
        io.BytesIO(), output, model_path=None, device="auto", compute_type="", preload=False
    )
    assert json.loads(output.getvalue()) == {"error": "dependency_missing"}


def test_worker_checks_duration_before_language_detection_or_recognition():
    worker = module("worker")
    with pytest.raises(worker.TooLong) as caught:
        worker.transcribe(object(), decode, b"x" * 16_001, None, 1)
    assert caught.value.args[0] == 16_001 / 16_000


@pytest.mark.parametrize(
    "gpu_count,expected_device,expected_precision",
    [
        (0, "cpu", "int8"),
        (1, "cuda", "float16"),
    ],
)
@pytest.mark.parametrize("preload", [True, False])
def test_offline_worker_stream(
    monkeypatch, tmp_path, gpu_count, expected_device, expected_precision, preload
):
    calls = []

    class FakeModel(ModelShape):
        def __init__(self, path, **options):
            assert path == str(tmp_path)
            assert options == {
                "device": expected_device,
                "compute_type": expected_precision,
                "local_files_only": True,
            }
            calls.append("load")

        def transcribe(self, samples, **options):
            calls.append(samples)
            return [], SimpleNamespace(duration=1.0, language=options["language"])

    monkeypatch.setitem(
        sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: gpu_count)
    )
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeModel))
    monkeypatch.setitem(sys.modules, "faster_whisper.audio", SimpleNamespace(decode_audio=decode))

    class Output(io.BytesIO):
        def flush(self):
            if self.getvalue().count(b"\n") == 1:
                assert calls == (["load"] if preload else [])

    output = Output()
    requests = b'{"size": 3, "language": "en", "max_seconds": 60}\nabc{"size": 3, "language": "zh", "max_seconds": 60}\ndef'
    module("worker").serve(
        io.BytesIO(requests),
        output,
        model_path=tmp_path,
        device="auto",
        compute_type="",
        preload=preload,
    )
    ready, first, second = map(json.loads, output.getvalue().splitlines())
    assert calls == ["load", b"abc", b"def"]
    assert ready == {"ready": True, "device": expected_device}
    assert first["result"]["language"] == "en" and second["result"]["language"] == "zh"
    assert first["result"]["no_speech"] and second["result"]["no_speech"]
