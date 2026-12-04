"""API auth and rate-limit tests. No database or LLM needed."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.security import SlidingWindowRateLimiter
from app.config import get_settings


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("API_KEY", "test-key")
    get_settings.cache_clear()
    from app.main import create_app

    yield TestClient(create_app())
    get_settings.cache_clear()


def test_health_is_public(client) -> None:
    assert client.get("/v1/health").status_code == 200


def test_missing_api_key_rejected(client) -> None:
    assert client.get("/v1/history").status_code == 401


def test_wrong_api_key_rejected(client) -> None:
    assert client.get("/v1/history", headers={"X-API-Key": "nope"}).status_code == 401


def test_correct_api_key_accepted(client) -> None:
    r = client.get("/v1/history", headers={"X-API-Key": "test-key"})
    assert r.status_code == 200
    assert r.json() == {"items": []}


def test_feedback_validates_input(client) -> None:
    r = client.post(
        "/v1/feedback",
        headers={"X-API-Key": "test-key"},
        json={"query_id": "<script>", "correct": True},
    )
    assert r.status_code == 422


def test_rate_limiter_blocks_after_limit() -> None:
    limiter = SlidingWindowRateLimiter(window_s=60)
    for _ in range(3):
        limiter.check("1.2.3.4", limit=3)
    with pytest.raises(HTTPException) as info:
        limiter.check("1.2.3.4", limit=3)
    assert info.value.status_code == 429
    assert "Retry-After" in info.value.headers
    limiter.check("5.6.7.8", limit=3)  # other clients unaffected


def test_query_returns_503_when_database_is_down(client, monkeypatch) -> None:
    import app.api.routes as routes

    def boom():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(routes, "_SCHEMA_CACHE", None)
    monkeypatch.setattr(routes, "introspect", lambda engine: boom())
    r = client.post("/v1/query", headers={"X-API-Key": "test-key"}, json={"question": "how many customers"})
    assert r.status_code == 503
    assert "connection refused" not in r.text
