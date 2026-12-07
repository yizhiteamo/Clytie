"""Single-request cloud transcription. Audio remains in memory."""

import asyncio
import json
from uuid import uuid4

from clytie.sdk import CredentialUnavailable, PluginUnavailable, Transcript

EXTENSIONS = {"audio/mpeg": "mp3", "audio/wav": "wav", "audio/ogg": "ogg"}


def multipart(audio, model, language, keywords):
    extension = EXTENSIONS[audio.media_type]
    boundary = uuid4().hex
    fields = [("model", model)]
    if language:
        fields.append(("languages[]", language))
    fields.extend(("keywords[]", word) for word in keywords)
    chunks = []
    for name, value in fields:
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    chunks.extend(
        [
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.{extension}"\r\n'
                f"Content-Type: {audio.media_type}\r\n\r\n"
            ).encode(),
            audio.data,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    return "multipart/form-data; boundary=" + boundary, b"".join(chunks)


def decode(response):
    if response.status in (401, 403):
        raise PluginUnavailable("http_" + str(response.status))
    if not 200 <= response.status < 300:
        raise ValueError("transcription_http_error")
    try:
        data = json.loads(response.body)
    except (UnicodeError, ValueError):
        raise ValueError("invalid_transcription_json") from None
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise ValueError("invalid_transcription_result")
    text = data["text"].strip()
    languages = data.get("languages", [])
    if not isinstance(languages, list) or (languages and not isinstance(languages[0], dict)):
        raise ValueError("invalid_transcription_languages")
    language = languages[0].get("code") if languages else None
    if language is not None and not isinstance(language, str):
        raise ValueError("invalid_transcription_language")
    return Transcript(text=text, language=language, no_speech=not text)


class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        self.model = ctx.config.get("model", "gpt-transcribe")
        self.url = (
            ctx.config.get("base_url", "https://api.openai.com/v1").rstrip("/")
            + "/audio/transcriptions"
        )
        self.variant = ctx.config.get("zh_variant", "zh-cn")

    def create_transcriber(self):
        return self

    async def stop(self):
        pass

    async def _request(self, audio, language, keywords, cancel):
        if not hasattr(self.ctx, "credentials"):
            raise PluginUnavailable("credentials_unavailable")
        try:
            key = await self.ctx.credentials.read(self.ctx.config["api_key_ref"])
        except CredentialUnavailable as exc:
            raise PluginUnavailable(exc.code) from None
        cancel.raise_if_cancelled()
        content_type, body = multipart(audio, self.model, language, keywords)
        return await self.ctx.http.request(
            "POST",
            self.url,
            headers=dict([("Authorization", "Bearer " + key), ("Content-Type", content_type)]),
            body=body,
            # The core enforces the actual deadline, including fetch and queue time.
            timeout_s=120,
            follow_redirects=False,
        )

    async def transcribe(self, audio, *, language, max_seconds, hints=(), cancel):
        cancel.raise_if_cancelled()
        start = self.ctx.clock.monotonic()
        if language == "zh":
            language = self.variant
        keywords = [word for word in hints if not any(c in word for c in "<>\r\n")]
        request = asyncio.create_task(self._request(audio, language, keywords, cancel))
        cancelled = asyncio.create_task(cancel.wait())
        status = None
        result = "failed"
        try:
            await asyncio.wait((request, cancelled), return_when=asyncio.FIRST_COMPLETED)
            cancel.raise_if_cancelled()
            response = await request
            status = response.status
            transcript = decode(response)
            result = "no_speech" if transcript.no_speech else "ok"
            return transcript
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except PluginUnavailable:
            result = "unavailable"
            raise
        finally:
            for task in (request, cancelled):
                if not task.done():
                    task.cancel()
            await asyncio.gather(request, cancelled, return_exceptions=True)
            self.ctx.log.info(
                "transcription.finished",
                model=self.model,
                http_status=status,
                size_bytes=len(audio.data),
                elapsed_s=self.ctx.clock.monotonic() - start,
                result=result,
                filtered_keywords=len(hints) - len(keywords),
            )
