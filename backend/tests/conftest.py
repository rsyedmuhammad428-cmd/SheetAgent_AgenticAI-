"""
Test setup: isolated SQLite DB + workspace, no Redis, and a scripted fake LLM
installed at the single provider seam (llm_controller.generate).
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="sheetagent-tests-"))
os.environ.update({
    "DATABASE_URL": f"sqlite+aiosqlite:///{(_TMP / 'test.db').as_posix()}",
    "WORKSPACE_PATH": str(_TMP / "workspace"),
    "REDIS_URL": "",
    "GEMINI_API_KEY": "test-gemini-key",
    "GEMINI_MODEL": "gemini-test",
    "OPENROUTER_API_KEY": "test-openrouter-key",
    "ENVIRONMENT": "test",
    "SECRET_KEY": "test-secret-key-that-is-long-enough-1234567890",
    "LLM_MAX_RETRIES": "0",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402


class FakeLLM:
    """Scripted stand-in for llm_controller.generate.

    - router calls (system prompt of the planner) pop from `router_queue`
    - vision calls pop from `vision_queue`
    - other prompts are matched by substring in `rules`, else `default`
    Values may be str, dict/list (JSON-encoded) or Exception (-> error result).
    """

    def __init__(self):
        self.calls: list[dict] = []
        self.router_queue: list = []
        self.vision_queue: list = []
        self.rules: list[tuple[str, object]] = []
        self.default: object = "OK"

    def _out(self, value):
        if isinstance(value, Exception):
            return {"status": "error", "message": str(value), "codes": []}
        if not isinstance(value, str):
            value = json.dumps(value)
        return {"status": "success", "text": value, "provider": "fake"}

    async def generate(self, prompt, *, images=None, json_mode=False, system=None):
        self.calls.append({"prompt": prompt, "images": images, "json_mode": json_mode,
                           "system": system})
        if system and "planner of SheetAgent" in system:
            return self._out(self.router_queue.pop(0) if self.router_queue
                             else {"action": "answer"})
        if images:
            return self._out(self.vision_queue.pop(0) if self.vision_queue else "")
        for needle, value in self.rules:
            if needle in prompt:
                return self._out(value)
        if "Analyze this user request DEEPLY" in prompt:
            return self._out({"workbook_title": "Test Workbook", "domain": "education",
                              "user_intent_summary": "test", "suggested_sheets": [],
                              "chart_type_requested": "bar"})
        return self._out(self.default)

    def prompts_with(self, needle: str) -> list[str]:
        return [c["prompt"] for c in self.calls if needle in c["prompt"]]


@pytest.fixture
def fake_llm(monkeypatch):
    from app.services.llm_failover import llm_controller
    fake = FakeLLM()
    monkeypatch.setattr(llm_controller, "generate", fake.generate)
    return fake


@pytest.fixture(scope="session")
def app_client():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        yield client


_user_counter = 0


def make_user(client) -> dict:
    global _user_counter
    _user_counter += 1
    r = client.post("/api/auth/register", json={
        "full_name": f"Tester {_user_counter}",
        "email": f"tester{_user_counter}@example.com",
        "password": "correct-horse-battery",
    })
    assert r.status_code == 200, r.text
    data = r.json()
    return {"id": data["user"]["id"], "headers": {"Authorization": f"Bearer {data['access_token']}"}}


@pytest.fixture
def user(app_client):
    return make_user(app_client)


@pytest.fixture
def other_user(app_client):
    return make_user(app_client)


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP, ignore_errors=True)
