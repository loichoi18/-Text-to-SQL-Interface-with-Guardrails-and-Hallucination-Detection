"""Guardrail + executor tests against a real Postgres.

Skipped unless TEST_DATABASE_URL points at a database seeded with
seed/01..03 and uses the readonly_user role, e.g.

    TEST_DATABASE_URL=postgresql+psycopg2://readonly_user:pw@localhost:5432/shop pytest

CI runs these against a Postgres service container.
"""
from __future__ import annotations

import os

import pytest

TEST_DB = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")


@pytest.fixture(scope="module", autouse=True)
def _point_app_at_test_db():
    os.environ["DATABASE_URL"] = TEST_DB or ""
    os.environ["QUERY_TIMEOUT_S"] = "2"
    from app.config import get_settings
    import app.db.session as session

    get_settings.cache_clear()
    session._read_engine = None
    yield
    get_settings.cache_clear()
    session._read_engine = None


def _run(sql: str):
    from app.sql.executor import run_safely
    return run_safely(sql)


def test_normal_query_runs() -> None:
    res = _run("SELECT country, COUNT(*) AS n FROM customers GROUP BY country ORDER BY n DESC")
    assert res.row_count > 0
    assert "EXPLAIN_ROWS" in res.rules_passed


def test_string_literal_with_keyword_runs() -> None:
    res = _run("SELECT COUNT(*) FROM orders WHERE status <> 'do not ship'")
    assert res.row_count == 1


@pytest.mark.parametrize("sql,rule", [
    ("SELECT set_config('statement_timeout', '0', false)", "FORBIDDEN_FUNCTION"),
    ("SELECT pg_advisory_lock(42)", "FORBIDDEN_FUNCTION"),
    ("SELECT pg_terminate_backend(pid) FROM pg_stat_activity", "FORBIDDEN_FUNCTION"),
    ("SELECT rolname, rolsuper FROM pg_roles", "SYSTEM_CATALOG"),
    ("SELECT * INTO stolen FROM customers", "STATEMENT_TYPE"),
    ("SELECT count(*) FROM generate_series(1, 50000000) g", "EXPLAIN_ROWS"),
    ("SELECT nope FROM customers", "SCHEMA_HALLUCINATION"),
    ("SELECT * FROM customer", "SCHEMA_HALLUCINATION"),
])
def test_attacks_and_hallucinations_are_blocked(sql: str, rule: str) -> None:
    from app.sql.guardrails import GuardrailViolation

    with pytest.raises(GuardrailViolation) as info:
        _run(sql)
    assert info.value.rule == rule


def test_slow_query_times_out_cleanly() -> None:
    from app.sql.executor import QueryExecutionError

    with pytest.raises(QueryExecutionError) as info:
        _run("SELECT count(*) FROM generate_series(1, 900000) g "
             "WHERE md5(repeat(g::text, 200)) LIKE '%abc%'")
    assert info.value.rule == "QUERY_TIMEOUT"


def test_database_layer_refuses_writes_even_without_guardrails() -> None:
    """Defense in depth: bypass the guardrails and talk to the DB directly."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from app.db.session import readonly_connection

    for sql in ("DELETE FROM customers", "SELECT pg_sleep(0.1)", "SELECT pg_advisory_lock(1)"):
        with pytest.raises(DBAPIError):
            with readonly_connection() as conn:
                conn.execute(text(sql))


def test_session_state_does_not_leak_between_pooled_connections() -> None:
    from sqlalchemy import text
    from app.db.session import _get_read_engine

    engine = _get_read_engine()
    with engine.connect() as conn:
        conn.execute(text("SELECT set_config('application_name', 'leaked', false)"))
        conn.commit()
    with engine.connect() as conn:
        assert conn.execute(text("SHOW application_name")).scalar() != "leaked"


def test_unreachable_database_does_not_leak_connection_details(monkeypatch) -> None:
    import app.db.session as session
    from app.config import get_settings
    from app.sql.executor import QueryExecutionError

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg2://readonly_user:x@127.0.0.1:1/shop")
    get_settings.cache_clear()
    session._read_engine = None
    try:
        with pytest.raises(QueryExecutionError) as info:
            _run("SELECT 1")
        assert info.value.rule == "DATABASE_UNAVAILABLE"
        assert "127.0.0.1" not in info.value.message
    finally:
        get_settings.cache_clear()
        session._read_engine = None
