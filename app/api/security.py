"""Request-level protection for the public API.

* API key  - optional shared secret sent as `X-API-Key`. When API_KEY is
             unset, auth is disabled and a warning is logged at startup.
* Rate limit - sliding one-minute window per client IP. Every /v1/query
             call costs several LLM requests, so an open endpoint is a
             direct path to burning the Gemini quota / budget.

Both are in-process and dependency-free, which is enough for a single
API container. Behind several replicas, move the limiter to Redis or the
API gateway.
"""
from __future__ import annotations

import hmac
import threading
import time
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request, status

from app.config import get_settings


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = get_settings().api_key
    if not expected:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API key.",
        )


class SlidingWindowRateLimiter:
    def __init__(self, window_s: float = 60.0) -> None:
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, limit: int) -> None:
        if limit <= 0:
            return
        now = time.monotonic()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] > self.window_s:
                hits.popleft()
            if len(hits) >= limit:
                retry_after = int(self.window_s - (now - hits[0])) + 1
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Try again shortly.",
                    headers={"Retry-After": str(retry_after)},
                )
            hits.append(now)
            if len(self._hits) > 10_000:  # bound memory under IP churn
                for k in [k for k, v in self._hits.items() if not v]:
                    del self._hits[k]


_query_limiter = SlidingWindowRateLimiter()
_feedback_limiter = SlidingWindowRateLimiter()


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def rate_limit_queries(request: Request) -> None:
    _query_limiter.check(_client_key(request), get_settings().rate_limit_per_minute)


def rate_limit_feedback(request: Request) -> None:
    # Feedback is cheap (no LLM call), so it gets its own, looser budget
    # instead of eating into the query budget.
    _feedback_limiter.check(_client_key(request), get_settings().rate_limit_per_minute * 3)
