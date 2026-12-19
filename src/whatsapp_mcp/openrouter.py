"""Minimal OpenRouter chat-completions client (same approach as AllAlong's ModelClient)."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_DIGEST_MODEL = "qwen/qwen3.8-omni-flash"


def _message_text(message: dict[str, Any]) -> str:
    """Read the assistant text. Some models return content as a list of parts."""
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        bits: list[str] = []
        for part in content:
            if isinstance(part, str):
                bits.append(part)
            elif isinstance(part, dict):
                text = part.get("text") or part.get("content") or ""
                if isinstance(text, str):
                    bits.append(text)
        joined = "\n".join(bit for bit in bits if bit.strip())
        if joined.strip():
            return joined
    for key in ("reasoning", "reasoning_content"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return content if isinstance(content, str) else ""


@dataclass(frozen=True)
class ChatCompletionResult:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float
    finish_reason: str | None = None


class OpenRouterError(RuntimeError):
    """Raised when OpenRouter returns an error or is not configured."""


class OpenRouterClient:
    """Thin HTTP client for OpenRouter ``/chat/completions`` (multimodal)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        app_title: str = "whatsapp-mcp",
        referer: str = "https://whatsapp-mcp.local",
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY") or "").strip()
        self.base_url = (base_url or os.environ.get("OPENROUTER_BASE_URL") or DEFAULT_OPENROUTER_BASE_URL).rstrip(
            "/"
        )
        self.app_title = app_title
        self.referer = referer

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int = 2000,
        temperature: float = 0.1,
        json_mode: bool = True,
        timeout_s: float = 90.0,
        provider_order: list[str] | None = None,
        reasoning_effort: str | None = "minimal",
    ) -> ChatCompletionResult:
        if not self.api_key:
            raise OpenRouterError(
                "OPENROUTER_API_KEY is not configured. Add it to local/.env "
                "(same key AllAlong uses is fine)."
            )

        import time

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        if provider_order:
            body["provider"] = {"order": provider_order, "allow_fallbacks": False}

        t0 = time.perf_counter()
        try:
            data = self._post("/chat/completions", body, timeout_s=timeout_s)
        except OpenRouterError as exc:
            # Some free / OSS providers reject response_format=json_object; retry once without it.
            if json_mode and "400" in str(exc):
                body.pop("response_format", None)
                data = self._post("/chat/completions", body, timeout_s=timeout_s)
            else:
                raise
        latency_ms = (time.perf_counter() - t0) * 1000.0

        choices = data.get("choices") or []
        text = _message_text(choices[0].get("message") or {}) if choices else ""
        usage = data.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        cost = usage.get("cost")
        cost_usd = float(cost) if isinstance(cost, (int, float)) else 0.0

        finish = None
        if choices:
            finish = choices[0].get("finish_reason")
            if not isinstance(finish, str):
                finish = None
        return ChatCompletionResult(
            text=text,
            model=str(data.get("model") or model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
            latency_ms=round(latency_ms, 1),
            finish_reason=finish,
        )

    def transcribe(
        self,
        *,
        audio_b64: str,
        audio_format: str,
        model: str | None = None,
        timeout_s: float = 90.0,
    ) -> str:
        """Speech-to-text via OpenRouter ``/audio/transcriptions`` (Whisper etc.)."""
        if not self.api_key:
            raise OpenRouterError("OPENROUTER_API_KEY is not configured")
        stt_model = (model or os.environ.get("WHATSAPP_MCP_DIGEST_STT_MODEL") or "openai/whisper-1").strip()
        data = self._post(
            "/audio/transcriptions",
            {
                "model": stt_model,
                "input_audio": {"data": audio_b64, "format": audio_format},
            },
            timeout_s=timeout_s,
        )
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise OpenRouterError("OpenRouter STT returned empty transcript")
        return text.strip()

    def _post(self, path: str, body: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": self.referer,
                "X-Title": self.app_title,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            raise OpenRouterError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise OpenRouterError(f"OpenRouter request failed: {exc.reason}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise OpenRouterError("OpenRouter returned non-JSON response") from exc
        if not isinstance(parsed, dict):
            raise OpenRouterError("OpenRouter returned unexpected JSON shape")
        return parsed
