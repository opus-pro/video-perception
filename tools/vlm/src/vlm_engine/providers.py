"""VLM provider backends managed by the user."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import urllib.error
import urllib.request
from typing import Protocol


class ModelBackend(Protocol):
    """Transport boundary implemented by local and remote model serving."""

    name: str
    # Values the backend accepts for ``detail``; empty when it has no such setting.
    detail_levels: tuple[str, ...]

    def query(
        self, image_path: str, system_prompt: str, user_prompt: str, model: str,
        detail: str | None = None,
    ) -> tuple[dict, dict]:
        """Run one structured vision inference request.

        ``detail`` picks the backend's image detail setting; ``None`` leaves the
        backend default. Returns the parsed JSON observation and the token usage the backend
        reported, normalised by ``usage``. A backend that reports nothing
        returns ``None`` for both counts.
        """


def usage(input_tokens, output_tokens) -> dict:
    """Normalise backend token counts; ``None`` means the backend did not report it."""
    return {"input_tokens": input_tokens, "output_tokens": output_tokens}


def get_provider(backend: str | None = None) -> ModelBackend:
    """Return a provider based on VIDEO_PERCEPTION_VLM_BACKEND env var or explicit backend."""
    backend = backend or os.environ.get("VIDEO_PERCEPTION_VLM_BACKEND", "ollama")
    if backend == "gemini":
        return GeminiProvider()
    elif backend == "ollama":
        return OllamaProvider()
    config_json = os.environ.get("VIDEO_PERCEPTION_PROVIDER_CONFIG")
    if config_json:
        config = json.loads(config_json)
        if config.get("id") != backend:
            raise RuntimeError(
                "VIDEO_PERCEPTION_PROVIDER_CONFIG does not match selected backend"
            )
        runtime = config.get("runtime", {})
        runtime_type = runtime.get("type")
        if runtime_type == "openai-compatible":
            return OpenAICompatibleProvider(runtime)
        if runtime_type == "ollama-compatible":
            return OllamaProvider(_resolve_base_url(runtime, "http://localhost:11434"))
    raise ValueError(f"Unknown model backend: {backend}")


class OllamaProvider:
    """Local Ollama model-serving adapter."""

    name = "ollama"
    detail_levels: tuple[str, ...] = ()

    def __init__(self, base_url: str | None = None):
        self.base_url = base_url

    def query(
        self, image_path: str, system_prompt: str, user_prompt: str, model: str,
        detail: str | None = None,
    ) -> tuple[dict, dict]:
        _check_detail(self, detail)
        url = self.base_url or os.environ.get("OLLAMA_URL", "http://localhost:11434")
        with open(image_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt, "images": [img_b64]})

        payload = json.dumps({
            "model": model,
            "messages": messages,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
        }).encode()

        req = urllib.request.Request(
            f"{url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        data = _send(req)
        return (
            json.loads(data["message"]["content"]),
            usage(data.get("prompt_eval_count"), data.get("eval_count")),
        )


class OpenAICompatibleProvider:
    """User-declared OpenAI-compatible endpoint.

    The manifest carries only environment-variable names, never credential
    values. This adapter is intentionally model-list agnostic so a new model
    does not require a Video Perception release.

    Some models reject parts of the request: reasoning models accept only the
    default temperature, and some endpoints refuse ``json_object`` output.
    ``"temperature": null`` and ``"json_mode": false`` in the runtime leave
    those fields out.
    """

    name = "openai-compatible"
    detail_levels = ("low", "high", "auto")

    def __init__(self, runtime: dict):
        self.runtime = runtime
        self.base_url = _resolve_base_url(runtime, "")
        if not self.base_url:
            raise RuntimeError("OpenAI-compatible provider has no base URL")

    def query(
        self, image_path: str, system_prompt: str, user_prompt: str, model: str,
        detail: str | None = None,
    ) -> tuple[dict, dict]:
        _check_detail(self, detail)
        with open(image_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()

        image_url = {"url": f"data:{_mime(image_path)};base64,{img_b64}"}
        if detail:
            image_url["detail"] = detail
        text = f"{system_prompt}\n\n{user_prompt}" if system_prompt else user_prompt
        body = {
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "image_url", "image_url": image_url},
                ],
            }],
        }
        temperature = self.runtime.get("temperature", 0.1)
        if temperature is not None:
            body["temperature"] = temperature
        if self.runtime.get("json_mode", True):
            body["response_format"] = {"type": "json_object"}
        payload = json.dumps(body).encode()

        headers = {"Content-Type": "application/json"}
        credential_env = self.runtime.get("credential_env")
        if credential_env:
            credential = os.environ.get(credential_env)
            if not credential:
                raise RuntimeError(f"credential environment variable {credential_env} is not set")
            headers["Authorization"] = f"Bearer {credential}"

        request = urllib.request.Request(
            f"{self.base_url.rstrip('/')}/chat/completions",
            data=payload,
            headers=headers,
        )
        data = _send(request)
        reported = data.get("usage") or {}
        return (
            _parse_json(data["choices"][0]["message"]["content"]),
            usage(reported.get("prompt_tokens"), reported.get("completion_tokens")),
        )


def _mime(path: str) -> str:
    """The image's media type from its extension; keyframes are PNG."""
    return mimetypes.guess_type(path)[0] or "image/png"


def _parse_json(text: str) -> dict:
    """Parse a JSON reply, also when the model wraps it in a code fence or a sentence."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        return json.loads(fenced.group(1))
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        raise ValueError(f"no JSON object in model reply: {text[:120]!r}")
    return json.loads(text[start:end + 1])


def _send(request: urllib.request.Request) -> dict:
    """Send a request and parse the JSON reply; an HTTP error carries the start of the server's answer."""
    try:
        response = urllib.request.urlopen(request, timeout=120)
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode(errors="replace").strip()
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    return json.loads(response.read())


def _check_detail(provider, detail: str | None) -> None:
    if detail is not None and detail not in provider.detail_levels:
        accepted = ", ".join(provider.detail_levels) or "none"
        raise ValueError(f"{provider.name} does not accept detail {detail!r} (accepted: {accepted})")


def _resolve_base_url(runtime: dict, default: str) -> str:
    env_name = runtime.get("base_url_env")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].rstrip("/")
    return str(runtime.get("base_url") or default).rstrip("/")


class GeminiProvider:
    """Google Gemini via REST API (no SDK dependency)."""

    name = "gemini"
    detail_levels = ("low", "medium", "high")

    def query(
        self, image_path: str, system_prompt: str, user_prompt: str, model: str,
        detail: str | None = None,
    ) -> tuple[dict, dict]:
        _check_detail(self, detail)
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY not set for model_backend provider=gemini"
            )

        with open(image_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()

        parts = []
        if system_prompt:
            parts.append({"text": system_prompt + "\n\n" + user_prompt})
        else:
            parts.append({"text": user_prompt})
        parts.append({
            "inline_data": {"mime_type": _mime(image_path), "data": img_b64},
        })

        config = {"temperature": 0.1, "responseMimeType": "application/json"}
        if detail:
            config["mediaResolution"] = f"MEDIA_RESOLUTION_{detail.upper()}"
        payload = json.dumps({"contents": [{"parts": parts}], "generationConfig": config}).encode()

        # GOOGLE_GEMINI_BASE_URL, as in Gemini CLI, sends requests to a compatible gateway instead.
        base = os.environ.get("GOOGLE_GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")
        url = f"{base}/v1beta/models/{model}:generateContent"
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json", "x-goog-api-key": api_key}
        )
        data = _send(req)

        text = data["candidates"][0]["content"]["parts"][0]["text"]
        reported = data.get("usageMetadata") or {}
        return (
            json.loads(text),
            usage(reported.get("promptTokenCount"), reported.get("candidatesTokenCount")),
        )
