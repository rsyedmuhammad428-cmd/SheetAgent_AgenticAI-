"""
LLM provider failover: Gemini (primary) → OpenRouter (fallback).

- One shared httpx.AsyncClient (connection reuse; closed on app shutdown).
- Text and vision: pass `images=[(bytes, mime_type), ...]`.
- `json_mode=True` asks Gemini for application/json output.
- Per provider: retries 429 / 5xx / timeouts with short backoff, then fails
  over. 400/401/403/404 fail over immediately (bad key, model or request).
- A simple circuit breaker skips a provider for a cooldown after repeated
  failures, so a dead provider does not add latency to every request.

`generate()` returns a dict: {"status": "success", "text", "provider"} or
{"status": "error", "message", "codes"}. The error message only contains
"429" when every provider tried was rate-limited, so quota_helper shows the
quota message only when it is actually a quota problem.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

ImagePart = tuple[bytes, str]  # (raw bytes, mime type)

_RETRYABLE = {408, 429, 500, 502, 503, 504}
_MAX_BACKOFF = 8.0


def _clean(value: Optional[str]) -> str:
    if value is None:
        return ""
    cleaned = str(value).strip()
    while len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"`", "'", '"'}:
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _is_configured(value: str) -> bool:
    return bool(value and value.lower() not in {"missing", "none", "null", "undefined"})


@dataclass
class _Breaker:
    threshold: int = 3
    cooldown: float = 120.0
    failures: int = 0
    tripped_at: float = 0.0

    def allow(self) -> bool:
        if self.failures < self.threshold:
            return True
        if time.monotonic() - self.tripped_at > self.cooldown:
            self.failures = 0
            return True
        return False

    def ok(self) -> None:
        self.failures = 0

    def fail(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.tripped_at = time.monotonic()


@dataclass
class _Attempt:
    provider: str
    status: Optional[int]
    detail: str = ""


class _ProviderFailure(Exception):
    def __init__(self, status: Optional[int], detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class LLMFailoverController:
    gemini_key: str = field(default_factory=lambda: _clean(settings.gemini_api_key))
    gemini_model: str = field(default_factory=lambda: _clean(settings.gemini_model))
    openrouter_key: str = field(default_factory=lambda: _clean(settings.openrouter_api_key))
    openrouter_model: str = field(default_factory=lambda: _clean(settings.openrouter_model))
    openrouter_vision_model: str = field(
        default_factory=lambda: _clean(settings.openrouter_vision_model)
    )

    def __post_init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._breakers = {"gemini": _Breaker(), "openrouter": _Breaker()}

    # ── HTTP client ──────────────────────────────────────────────────────────
    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=10.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    # ── Provider calls ───────────────────────────────────────────────────────
    def _gemini_enabled(self) -> bool:
        return _is_configured(self.gemini_key) and _is_configured(self.gemini_model)

    def _openrouter_enabled(self, vision: bool) -> bool:
        model = self.openrouter_vision_model if vision else self.openrouter_model
        return _is_configured(self.openrouter_key) and _is_configured(model)

    async def _call_gemini(
        self, prompt: str, images: Sequence[ImagePart], json_mode: bool, system: Optional[str]
    ) -> str:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.gemini_model}:generateContent"
        )
        parts: list[dict[str, Any]] = [
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}
            for data, mime in images
        ]
        parts.append({"text": prompt})
        payload: dict[str, Any] = {"contents": [{"role": "user", "parts": parts}]}
        gen_cfg: dict[str, Any] = {}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        if gen_cfg:
            payload["generationConfig"] = gen_cfg
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}

        resp = await self._http().post(
            url, json=payload, headers={"x-goog-api-key": self.gemini_key}
        )
        if resp.status_code != 200:
            raise _ProviderFailure(resp.status_code, resp.text[:300])
        data = resp.json()
        try:
            text = "".join(
                p.get("text", "") for p in data["candidates"][0]["content"]["parts"]
            )
        except (KeyError, IndexError, TypeError):
            reason = (data.get("promptFeedback") or {}).get("blockReason") or "no candidates"
            raise _ProviderFailure(None, f"empty Gemini response ({reason})")
        if not text.strip():
            raise _ProviderFailure(None, "empty Gemini response")
        return text

    async def _call_openrouter(
        self, prompt: str, images: Sequence[ImagePart], json_mode: bool, system: Optional[str]
    ) -> str:
        model = self.openrouter_vision_model if images else self.openrouter_model
        if images:
            content: Any = [{"type": "text", "text": prompt}] + [
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"},
                }
                for data, mime in images
            ]
        else:
            content = prompt
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})

        resp = await self._http().post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.openrouter_key}",
                "Content-Type": "application/json",
                "X-Title": "SheetAgent",
            },
            json={"model": model, "messages": messages},
        )
        if resp.status_code != 200:
            raise _ProviderFailure(resp.status_code, resp.text[:300])
        try:
            text = resp.json()["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise _ProviderFailure(None, "malformed OpenRouter response")
        if not text.strip():
            raise _ProviderFailure(None, "empty OpenRouter response")
        return text

    async def _with_retries(self, name: str, call) -> str:
        attempts = max(1, settings.llm_max_retries + 1)
        for attempt in range(1, attempts + 1):
            try:
                return await call()
            except _ProviderFailure as e:
                if e.status not in _RETRYABLE or attempt == attempts:
                    raise
                wait = min(_MAX_BACKOFF, 1.5 * attempt)
                logger.warning("%s HTTP %s (attempt %d/%d), retrying in %.1fs",
                               name, e.status, attempt, attempts, wait)
                await asyncio.sleep(wait)
            except httpx.TimeoutException:
                if attempt == attempts:
                    raise _ProviderFailure(408, "timeout")
                logger.warning("%s timeout (attempt %d/%d)", name, attempt, attempts)
            except httpx.HTTPError as e:
                if attempt == attempts:
                    raise _ProviderFailure(503, f"network error: {e}")
                await asyncio.sleep(1.0)
        raise _ProviderFailure(None, "unreachable")  # pragma: no cover

    # ── Public API ───────────────────────────────────────────────────────────
    async def generate(
        self,
        prompt: str,
        *,
        images: Optional[Sequence[ImagePart]] = None,
        json_mode: bool = False,
        system: Optional[str] = None,
    ) -> dict[str, Any]:
        images = list(images or [])
        vision = bool(images)
        providers = []
        if self._gemini_enabled():
            providers.append(("gemini", self._call_gemini))
        if self._openrouter_enabled(vision):
            providers.append(("openrouter", self._call_openrouter))

        if not providers:
            return {
                "status": "error",
                "message": "No LLM provider is configured. Set GEMINI_API_KEY or OPENROUTER_API_KEY.",
                "codes": [],
            }

        tried: list[_Attempt] = []
        for name, fn in providers:
            breaker = self._breakers[name]
            if not breaker.allow():
                tried.append(_Attempt(name, None, "circuit open"))
                continue
            try:
                text = await self._with_retries(
                    name, lambda fn=fn: fn(prompt, images, json_mode, system)
                )
                breaker.ok()
                if tried:
                    logger.info("LLM success via %s after failover", name)
                return {"status": "success", "text": text, "provider": name}
            except _ProviderFailure as e:
                breaker.fail()
                tried.append(_Attempt(name, e.status, e.detail))
                logger.warning("LLM %s failed: HTTP %s %s", name, e.status, e.detail[:160])

        all_rate_limited = all(a.status == 429 for a in tried) and bool(tried)
        parts = []
        for a in tried:
            if a.status == 429:
                # Wording matters: quota_helper treats "429"/"rate limit" as a quota error,
                # which is only true when every provider was rate-limited.
                parts.append(f"{a.provider}: 429 rate limited" if all_rate_limited
                             else f"{a.provider}: temporarily throttled")
            elif a.status:
                parts.append(f"{a.provider}: HTTP {a.status}")
            else:
                parts.append(f"{a.provider}: {a.detail}")
        message = "All providers exhausted (" + "; ".join(parts) + ")"
        if any(a.status == 404 for a in tried):
            message += ". Check GEMINI_MODEL / OPENROUTER_MODEL names."
        elif any(a.status in (401, 403) for a in tried):
            message += ". Check your API keys."
        return {"status": "error", "message": message, "codes": [a.status for a in tried]}


llm_controller = LLMFailoverController()
