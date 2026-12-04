"""Gemini client tests against a mocked HTTP endpoint (no API key, no network)."""
from __future__ import annotations

import json

import pytest

httpx = pytest.importorskip("httpx2", reason="google-genai uses httpx2 for its HTTP transport")

from google import genai  # noqa: E402
from google.genai import types  # noqa: E402

from app.llm.client import LLMClient  # noqa: E402


def _gemini_response(text: str) -> dict:
    return {
        "candidates": [{
            "content": {"role": "model", "parts": [{"text": text}]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
    }


def _client(handler, attempts: int = 1) -> LLMClient:
    sdk = genai.Client(
        api_key="test-key",
        http_options=types.HttpOptions(
            httpx_client=httpx.Client(transport=httpx.MockTransport(handler)),
            retry_options=types.HttpRetryOptions(
                attempts=attempts, initial_delay=0.01, max_delay=0.02,
                http_status_codes=[429, 503],
            ),
        ),
    )
    return LLMClient(api_key="test-key", model="gemini-test", _client=sdk)


def test_generate_sql_sends_schema_and_parses_json() -> None:
    seen: dict = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        answer = {"sql": "SELECT COUNT(*) FROM customers", "explanation": "Counts customers.",
                  "confidence": 0.9, "tables_used": ["customers"]}
        return httpx.Response(200, json=_gemini_response(json.dumps(answer)))

    out = _client(handler).generate_sql(system="You write SQL.", user="How many customers?")

    assert out.sql == "SELECT COUNT(*) FROM customers"
    assert out.tables_used == ["customers"]
    assert "gemini-test:generateContent" in seen["url"]
    cfg = seen["body"]["generationConfig"]
    assert cfg["responseMimeType"] == "application/json"
    assert "sql" in json.dumps(cfg)  # JSON schema was sent
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "You write SQL."


def test_generate_text_returns_plain_text() -> None:
    def handler(request):
        return httpx.Response(200, json=_gemini_response("How many customers are there?"))

    assert _client(handler).generate_text(system="s", user="u") == "How many customers are there?"


def test_rate_limited_request_is_retried() -> None:
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        return httpx.Response(200, json=_gemini_response("ok"))

    assert _client(handler, attempts=3).generate_text(system="s", user="u") == "ok"
    assert calls["n"] == 2


def test_invalid_json_raises_clear_error() -> None:
    def handler(request):
        return httpx.Response(200, json=_gemini_response("not json"))

    with pytest.raises(RuntimeError, match="valid JSON"):
        _client(handler).generate_sql(system="s", user="u")


def test_missing_api_key_gives_actionable_message(monkeypatch) -> None:
    from app.config import get_settings

    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            LLMClient.from_settings()
    finally:
        get_settings.cache_clear()


def test_api_key_not_in_repr() -> None:
    def handler(request):
        return httpx.Response(200, json=_gemini_response("x"))

    assert "test-key" not in repr(_client(handler))
