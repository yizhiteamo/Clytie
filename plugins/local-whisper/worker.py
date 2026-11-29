"""本机转写子进程。标准输入依次传入一行请求头和指定长度的音频。"""

import io
import json
import logging
import os
import sys
from pathlib import Path

MAX_AUDIO_BYTES = 50 * 1024 * 1024
NO_SPEECH_THRESHOLD = 0.6
CHINESE_PROMPT = "以下是简体中文的语音转写。"
SAMPLE_RATE = 16_000


class TooLong(Exception):
    pass


def load_model(whisper_model, path, device, compute_type):
    model = whisper_model(
        str(path), device=device, compute_type=compute_type, local_files_only=True
    )
    if model.model.n_mels != model.feature_extractor.mel_filters.shape[0]:
        raise ValueError("incompatible_preprocessor")
    return model


def transcribe(model, decode_audio, data, language, max_seconds, hints=()):
    samples = decode_audio(io.BytesIO(data), sampling_rate=SAMPLE_RATE)
    duration = len(samples) / SAMPLE_RATE
    if duration > max_seconds:
        raise TooLong(duration)
    if len(samples) == 0:
        return {"text": "", "duration_s": 0.0, "language": language, "no_speech": True}
    if language is None:
        language = model.detect_language(audio=samples)[0] if model.model.is_multilingual else "en"
    if language == "zh":
        prompt = CHINESE_PROMPT
        if hints:
            prompt += "可能提到：" + "、".join(hints) + "。"
    else:
        prompt = ", ".join(hints) or None
    segments, info = model.transcribe(
        samples,
        language=language,
        vad_filter=True,
        condition_on_previous_text=False,
        no_speech_threshold=NO_SPEECH_THRESHOLD,
        initial_prompt=prompt,
    )
    text = "".join(s.text for s in segments if s.no_speech_prob <= NO_SPEECH_THRESHOLD).strip()
    return {
        "text": text[:1000],
        "duration_s": info.duration,
        "language": info.language,
        "no_speech": not text,
    }


def reply(output, **payload):
    output.write(json.dumps(payload, ensure_ascii=True, allow_nan=False).encode() + b"\n")
    output.flush()


def serve(source, output, *, model_path, device, compute_type, preload):
    try:
        import ctranslate2
        from faster_whisper import WhisperModel
        from faster_whisper.audio import decode_audio
    except (ImportError, OSError):
        reply(output, error="dependency_missing")
        return
    try:
        if device == "auto":
            device = "cuda" if ctranslate2.get_cuda_device_count() else "cpu"
        compute_type = compute_type or ("float16" if device == "cuda" else "int8")
        model = load_model(WhisperModel, model_path, device, compute_type) if preload else None
    except Exception:
        reply(output, error="model_unavailable")
        return
    reply(output, ready=True, device=device)
    while header := source.readline(4096):
        request = json.loads(header)
        size = request["size"]
        if type(size) is not int or not 0 < size <= MAX_AUDIO_BYTES:
            return
        audio = source.read(size)
        if len(audio) != size:
            return
        if model is None:
            try:
                model = load_model(WhisperModel, model_path, device, compute_type)
            except Exception:
                reply(output, error="model_unavailable")
                return
        try:
            result = transcribe(
                model,
                decode_audio,
                audio,
                request["language"],
                request["max_seconds"],
                request.get("hints", ()),
            )
            reply(output, result=result)
            del result
        except TooLong as exc:
            reply(output, error="too_long", duration_s=exc.args[0])
        except Exception:
            reply(output, error="transcription_failed")
            return
        finally:
            del audio


if __name__ == "__main__":
    # 固定协议独占原 stdout，第三方库的输出交给父进程丢弃。
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        logging.disable(logging.CRITICAL)
        os.environ["HF_HUB_OFFLINE"] = "1"
        serve(
            sys.stdin.buffer,
            output,
            model_path=Path(sys.argv[1]),
            device=sys.argv[2],
            compute_type=sys.argv[3],
            preload=sys.argv[4] == "1",
        )
