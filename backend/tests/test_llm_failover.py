"""Provider failover: Gemini -> OpenRouter, vision payloads, error classification."""
import json

import httpx
import pytest

from app.agents.quota_helper import is_provider_error, is_quota_error
from app.services.llm_failover import LLMFailoverController


GEMINI_OK = {"candidates": [{"content": {"parts": [{"text": "from gemini"}]}}]}
OR_OK = {"choices": [{"message": {"content": "from openrouter"}}]}


def _controller(handler, monkeypatch, retries=0):
    from app.config import settings
    monkeypatch.setattr(settings, "llm_max_retries", retries)

    async def no_sleep(_):
        return None
    monkeypatch.setattr("app.services.llm_failover.asyncio.sleep", no_sleep)

    c = LLMFailoverController(gemini_key="g", gemini_model="gemini-test", openrouter_key="o",
                              openrouter_model="text-model", openrouter_vision_model="vision-model")
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


async def test_gemini_success_uses_header_key_and_json_mode(monkeypatch):
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["key"] = req.headers.get("x-goog-api-key")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=GEMINI_OK)

    c = _controller(handler, monkeypatch)
    r = await c.generate("hi", json_mode=True, system="sys")
    assert r == {"status": "success", "text": "from gemini", "provider": "gemini"}
    assert "key=" not in seen["url"]  # key is not leaked into URLs/logs
    assert seen["key"] == "g"
    assert seen["body"]["generationConfig"]["responseMimeType"] == "application/json"
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "sys"


async def test_failover_to_openrouter_on_rate_limit(monkeypatch):
    calls = []

    def handler(req):
        calls.append(req.url.host)
        if "googleapis" in req.url.host:
            return httpx.Response(429, json={"error": "quota"})
        return httpx.Response(200, json=OR_OK)

    c = _controller(handler, monkeypatch, retries=1)
    r = await c.generate("hi")
    assert r["provider"] == "openrouter" and r["text"] == "from openrouter"
    assert calls.count("generativelanguage.googleapis.com") == 2  # 1 retry on 429


async def test_bad_model_fails_over_without_retry(monkeypatch):
    calls = []

    def handler(req):
        calls.append(req.url.host)
        if "googleapis" in req.url.host:
            return httpx.Response(404, json={"error": "model not found"})
        return httpx.Response(200, json=OR_OK)

    c = _controller(handler, monkeypatch, retries=3)
    r = await c.generate("hi")
    assert r["provider"] == "openrouter"
    assert calls.count("generativelanguage.googleapis.com") == 1


async def test_vision_payloads(monkeypatch):
    bodies = {}

    def handler(req):
        body = json.loads(req.content)
        if "googleapis" in req.url.host:
            bodies["gemini"] = body
            return httpx.Response(503)
        bodies["openrouter"] = body
        return httpx.Response(200, json=OR_OK)

    c = _controller(handler, monkeypatch)
    r = await c.generate("read this", images=[(b"\x89PNGdata", "image/png")])
    assert r["provider"] == "openrouter"
    g_parts = bodies["gemini"]["contents"][0]["parts"]
    assert g_parts[0]["inline_data"]["mime_type"] == "image/png"
    assert g_parts[-1]["text"] == "read this"
    assert bodies["openrouter"]["model"] == "vision-model"
    content = bodies["openrouter"]["messages"][-1]["content"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_empty_gemini_answer_fails_over(monkeypatch):
    def handler(req):
        if "googleapis" in req.url.host:
            return httpx.Response(200, json={"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}})
        return httpx.Response(200, json=OR_OK)

    c = _controller(handler, monkeypatch)
    assert (await c.generate("hi"))["provider"] == "openrouter"


async def test_all_rate_limited_is_quota_error(monkeypatch):
    c = _controller(lambda req: httpx.Response(429), monkeypatch)
    r = await c.generate("hi")
    assert r["status"] == "error"
    assert is_quota_error(Exception(r["message"]))


async def test_mixed_failures_are_provider_not_quota(monkeypatch):
    def handler(req):
        return httpx.Response(429 if "googleapis" in req.url.host else 401)

    c = _controller(handler, monkeypatch)
    r = await c.generate("hi")
    err = Exception(f"Failover error: {r['message']}")
    assert not is_quota_error(err)
    assert is_provider_error(err)
    assert "API keys" in r["message"]


async def test_circuit_breaker_skips_dead_provider(monkeypatch):
    calls = []

    def handler(req):
        calls.append(req.url.host)
        if "googleapis" in req.url.host:
            return httpx.Response(500)
        return httpx.Response(200, json=OR_OK)

    c = _controller(handler, monkeypatch)
    for _ in range(5):
        await c.generate("hi")
    assert calls.count("generativelanguage.googleapis.com") == 3  # tripped after 3


async def test_no_provider_configured():
    c = LLMFailoverController(gemini_key="missing", gemini_model="m", openrouter_key="",
                              openrouter_model="m", openrouter_vision_model="m")
    r = await c.generate("hi")
    assert r["status"] == "error" and "No LLM provider" in r["message"]
