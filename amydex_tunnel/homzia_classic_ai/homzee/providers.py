"""Provider adapters shared by chat, camera reasoning and speech on HAOS."""

import asyncio
import base64
from contextvars import ContextVar
import hashlib
import io
import json
import time
import re
import wave
import aiohttp

PROVIDERS = {
    "gemini": (
        "https://generativelanguage.googleapis.com/v1beta",
        ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
    ),
    "openai": ("https://api.openai.com/v1", ["gpt-4.1-mini", "gpt-4.1"]),
    "anthropic": (
        "https://api.anthropic.com/v1",
        ["claude-sonnet-4-5", "claude-haiku-4-5"],
    ),
    "ollama": ("https://ollama.com", ["gpt-oss:20b-cloud", "gpt-oss:120b-cloud"]),
}


class ProviderError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class Providers:
    def __init__(self, session, managed_keys=dict):
        self.session = session
        self.managed_keys = managed_keys
        self.managed_only = ContextVar("homzia_managed_ai_only", default=False)
        self.cooldowns = {}
        self.catalog = {}

    def configured_profile(self, config, speech=False):
        preferred = config.get("provider", "gemini")
        if speech:
            preferred = config.get("speechProvider") or preferred
        managed = self.managed_keys()
        eligible = ("gemini", "openai") if speech else tuple(PROVIDERS)
        for provider in (preferred, *eligible):
            if provider in eligible and (key := managed.get(provider)):
                return provider, PROVIDERS[provider][0], key
        if (not self.managed_only.get() and preferred in eligible
                and (key := config.get("keys", {}).get(preferred))):
            return preferred, PROVIDERS[preferred][0], key
        return None

    def profile(self, config, speech=False):
        if (profile := self.configured_profile(config, speech)) is not None:
            return profile
        raise ProviderError("Homzia AI does not have a provider configured.", 400)

    async def http(
        self, method, url, *, key=None, headers=None, body=None, data=None, binary=False
    ):
        headers = dict(headers or {})
        if key:
            headers["Authorization"] = "Bearer " + key
        try:
            async with self.session.request(
                method,
                url,
                headers=headers,
                json=body,
                data=data,
                timeout=aiohttp.ClientTimeout(total=40),
                allow_redirects=False,
            ) as response:
                if not 200 <= response.status < 300:
                    # Never forward provider payloads, keys or implementation paths.
                    message = {
                        401: "The provider rejected its API key. Update it in Homzia AI settings.",
                        403: "This model is not available to your provider account.",
                        429: "The provider quota is currently exhausted. Try later or update your plan.",
                    }.get(
                        response.status,
                        "The AI provider is temporarily unavailable. Please try again.",
                    )
                    raise ProviderError(message, response.status)
                return await response.read() if binary else await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ProviderError(
                "The AI provider could not be reached. Please try again."
            ) from error

    async def models(self, config, task="chat"):
        provider, base, key = self.profile(config)
        fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
        cache_key = (provider, fingerprint)
        cached = self.catalog.get(cache_key)
        if not cached or time.monotonic() - cached[0] > 1800:
            try:
                if provider == "gemini":
                    data = await self.http(
                        "GET",
                        base + "/models?pageSize=100",
                        headers={"x-goog-api-key": key},
                    )
                    models = data.get("models", [])
                elif provider == "openai":
                    data = await self.http("GET", base + "/models", key=key)
                    models = [{"name": m["id"]} for m in data.get("data", [])]
                elif provider == "ollama":
                    data = await self.http("GET", base + "/api/tags", key=key)
                    models = [{"name": m["name"]} for m in data.get("models", [])]
                elif provider == "anthropic":
                    data = await self.http(
                        "GET",
                        base + "/models",
                        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                    )
                    models = [{"name": m["id"]} for m in data.get("data", [])]
                else:
                    models = [{"name": m} for m in PROVIDERS[provider][1]]
                self.catalog[cache_key] = (time.monotonic(), models)
            except ProviderError:
                models = [{"name": m} for m in PROVIDERS[provider][1]]
        else:
            models = cached[1]
        names = []
        for m in models:
            name = m.get("name", "").removeprefix("models/")
            methods = m.get("supportedGenerationMethods", [])
            if provider == "gemini":
                if task == "live" and not (
                    "bidiGenerateContent" in methods
                    or "live" in name
                    or "native-audio" in name
                ):
                    continue
                if task == "live" and any(tag in name for tag in ("transcribe", "translate")):
                    continue
                if task == "tts" and "tts" not in name:
                    continue
                if task == "chat" and (
                    "generateContent" not in methods
                    and methods
                    or any(
                        s in name
                        for s in ["tts", "image", "embedding", "live", "audio"]
                    )
                ):
                    continue
            elif provider == "openai" and (
                not name.startswith(("gpt-", "o3", "o4"))
                or any(
                    s in name
                    for s in [
                        "audio",
                        "tts",
                        "transcribe",
                        "realtime",
                        "image",
                        "codex",
                        "search",
                        "instruct",
                    ]
                )
            ):
                continue
            names.append(name)
        preferred = (
            config.get("model")
            if task == "chat" and config.get("provider") == provider
            else None
        )

        def rank(name):
            version = re.search(
                r"(?:gemini-|gpt-|claude-[a-z]+-)([0-9]+)(?:[.-]([0-9]+))?", name
            )
            number = float(version[1] + "." + (version[2] or "0")) if version else 0
            return (
                1 if task == "live" and "thinking" in name else 0,
                0 if preferred == name else 1,
                0 if "flash-lite" in name or "flash_lite" in name else 1 if "flash" in name or "mini" in name or "haiku" in name else 2,
                -number,
                0
                if not any(x in name for x in ["preview", "experimental", "exp-"])
                else 1,
                name,
            )

        names.sort(key=rank)
        return list(
            dict.fromkeys(([preferred] if preferred and task == "chat" else []) + names)
        )[:12]

    async def generate(
        self, config, system, messages, image=None, image_mime="image/jpeg"
    ):
        provider, base, key = self.profile(config)
        fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
        models = await self.models(config)
        if image and provider == "ollama":
            models = [
                m
                for m in models
                if any(
                    tag in m.lower()
                    for tag in [
                        "vision",
                        "llava",
                        "-vl",
                        "vl:",
                        "gemma3",
                        "gemma-3",
                        "minicpm",
                    ]
                )
            ]
            if not models:
                raise ProviderError(
                    "The selected Ollama models do not support camera images. Select a vision-capable model or provider.",
                    400,
                )
        last = None
        for model in models[:4]:
            identity = (provider, fingerprint, model)
            if self.cooldowns.get(identity, 0) > time.monotonic():
                continue
            try:
                if provider == "gemini":
                    contents = [
                        {
                            "role": "model" if m["role"] == "assistant" else "user",
                            "parts": [{"text": m["content"]}],
                        }
                        for m in messages
                    ]
                    if image:
                        contents[-1]["parts"].append(
                            {
                                "inlineData": {
                                    "mimeType": image_mime,
                                    "data": base64.b64encode(image).decode(),
                                }
                            }
                        )
                    data = await self.http(
                        "POST",
                        f"{base}/models/{model}:generateContent",
                        headers={"x-goog-api-key": key},
                        body={
                            "systemInstruction": {"parts": [{"text": system}]},
                            "contents": contents,
                            "generationConfig": {
                                "temperature": 0.25,
                                "maxOutputTokens": 4096,
                                "responseMimeType": "application/json",
                            },
                        },
                    )
                    text = "".join(
                        p.get("text", "")
                        for c in data.get("candidates", [])
                        for p in c.get("content", {}).get("parts", [])
                        if not p.get("thought")
                    )
                elif provider == "anthropic":
                    amessages = messages
                    if image:
                        amessages = [
                            *messages[:-1],
                            {
                                **messages[-1],
                                "content": [
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "base64",
                                            "media_type": image_mime,
                                            "data": base64.b64encode(image).decode(),
                                        },
                                    },
                                    {"type": "text", "text": messages[-1]["content"]},
                                ],
                            },
                        ]
                    data = await self.http(
                        "POST",
                        base + "/messages",
                        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                        body={
                            "model": model,
                            "max_tokens": 4096,
                            "system": system,
                            "messages": amessages,
                        },
                    )
                    text = "".join(p.get("text", "") for p in data.get("content", []))
                elif provider == "ollama":
                    omessages = messages
                    if image:
                        omessages = [
                            *messages[:-1],
                            {
                                **messages[-1],
                                "images": [base64.b64encode(image).decode()],
                            },
                        ]
                    data = await self.http(
                        "POST",
                        base + "/api/chat",
                        key=key,
                        body={
                            "model": model,
                            "messages": [
                                {"role": "system", "content": system},
                                *omessages,
                            ],
                            "stream": False,
                            "format": "json",
                        },
                    )
                    text = data.get("message", {}).get("content", "")
                else:
                    prompt = [{"role": "system", "content": system}, *messages]
                    if image:
                        prompt[-1] = {
                            **prompt[-1],
                            "content": [
                                {"type": "text", "text": messages[-1]["content"]},
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": "data:"
                                        + image_mime
                                        + ";base64,"
                                        + base64.b64encode(image).decode()
                                    },
                                },
                            ],
                        }
                    data = await self.http(
                        "POST",
                        base + "/chat/completions",
                        key=key,
                        body={
                            "model": model,
                            "messages": prompt,
                            "response_format": {"type": "json_object"},
                        },
                    )
                    text = data["choices"][0]["message"]["content"]
                if not text:
                    raise ProviderError(
                        "The model returned no answer. Please try again."
                    )
                return text, model
            except ProviderError as error:
                last = error
                if error.status not in (403, 404, 429, 502, 503):
                    raise
                self.cooldowns[identity] = time.monotonic() + (
                    60 if error.status == 429 else 120
                )
        raise last or ProviderError(
            "No model is currently available within this provider’s quota.", 429
        )

    async def transcribe(self, config, audio, mime="audio/wav"):
        provider, base, key = self.profile(config, True)
        if provider == "openai":
            form = aiohttp.FormData()
            form.add_field("model", "gpt-4o-mini-transcribe")
            form.add_field("file", audio, filename="speech.wav", content_type=mime)
            return (
                await self.http(
                    "POST", base + "/audio/transcriptions", key=key, data=form
                )
            ).get("text", "")
        if provider == "gemini":
            # Speech uses the same configured provider key, never a second key.
            for model in await self.models({**config, "provider": "gemini"}):
                try:
                    data = await self.http(
                        "POST",
                        f"{base}/models/{model}:generateContent",
                        headers={"x-goog-api-key": key},
                        body={
                            "contents": [
                                {
                                    "parts": [
                                        {
                                            "text": "Transcribe only the speech, in its original language. No extra text."
                                        },
                                        {
                                            "inlineData": {
                                                "mimeType": mime,
                                                "data": base64.b64encode(
                                                    audio
                                                ).decode(),
                                            }
                                        },
                                    ]
                                }
                            ]
                        },
                    )
                    return "".join(
                        p.get("text", "")
                        for c in data.get("candidates", [])
                        for p in c.get("content", {}).get("parts", [])
                    )
                except ProviderError as error:
                    if error.status not in (404, 429, 503):
                        raise
        raise ProviderError(
            "This provider does not support speech. Select Gemini or OpenAI as the speech provider in Homzia AI settings.",
            400,
        )

    async def speak(self, config, text, voice):
        provider, base, key = self.profile(config, True)
        if provider == "openai":
            return await self.http(
                "POST",
                base + "/audio/speech",
                key=key,
                body={
                    "model": "gpt-4o-mini-tts",
                    "input": text,
                    "voice": "onyx" if voice == "male" else "coral",
                    "response_format": "wav",
                },
                binary=True,
            )
        if provider == "gemini":
            speech_config = {**config, "provider": "gemini"}
            for model in await self.models(speech_config, "tts"):
                try:
                    data = await self.http(
                        "POST",
                        f"{base}/models/{model}:generateContent",
                        headers={"x-goog-api-key": key},
                        body={
                            "contents": [
                                {
                                    "parts": [
                                        {
                                            "text": "Speak naturally and read the entire response in its original language: "
                                            + text
                                        }
                                    ]
                                }
                            ],
                            "generationConfig": {
                                "responseModalities": ["AUDIO"],
                                "speechConfig": {
                                    "voiceConfig": {
                                        "prebuiltVoiceConfig": {
                                            "voiceName": "Puck"
                                            if voice == "male"
                                            else "Kore"
                                        }
                                    }
                                },
                            },
                        },
                    )
                    chunks = [
                        base64.b64decode(p["inlineData"]["data"])
                        for c in data.get("candidates", [])
                        for p in c.get("content", {}).get("parts", [])
                        if p.get("inlineData", {}).get("data")
                    ]
                    if chunks:
                        pcm = b"".join(chunks)
                        buffer = io.BytesIO()
                        with wave.open(buffer, "wb") as out:
                            out.setnchannels(1)
                            out.setsampwidth(2)
                            out.setframerate(24000)
                            out.writeframes(pcm)
                        return buffer.getvalue()
                except ProviderError as error:
                    if error.status not in (404, 429, 503):
                        raise
        raise ProviderError(
            "Spoken replies are unavailable for this provider or its current quota.",
            400,
        )
