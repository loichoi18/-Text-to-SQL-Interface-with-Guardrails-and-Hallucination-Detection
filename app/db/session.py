"""SQLAlchemy engine wiring.

A single lazy engine that connects as the SELECT-only Postgres role. It is
used both for LLM-generated queries and for schema introspection, so the
API process never holds superuser credentials.

The engine is created on first access so importing this module does not
require a live database; tests can inspect the code without Postgres.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from app.config import get_settings

def _make_engine(url: str) -> Engine:
    engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, future=True)
    if engine.dialect.name == "postgresql":
        _reset_session_state_on_checkin(engine)
    return engine


def _reset_session_state_on_checkin(engine: Engine) -> None:
    """Wipe session-level state before a connection goes back to the pool.

    A rollback undoes the transaction, but not session-scoped side effects
    such as `set_config(..., false)` or advisory locks. Without this, one
    generated query could change settings for every later query that reuses
    the same pooled connection.
    """
    @event.listens_for(engine, "reset")
    def _discard_all(dbapi_conn, _record, _reset_state) -> None:  # pragma: no cover - needs Postgres
        # Runs after the pool's own rollback. If anything here raises, the
        # pool invalidates the connection instead of reusing it.
        previous = dbapi_conn.autocommit
        dbapi_conn.autocommit = True
        try:
            with dbapi_conn.cursor() as cur:
                cur.execute("DISCARD ALL")
        finally:
            dbapi_conn.autocommit = previous


_read_engine: Engine | None = None


def _get_read_engine() -> Engine:
    global _read_engine
    if _read_engine is None:
        _read_engine = _make_engine(get_settings().database_url)
    return _read_engine


def __getattr__(name: str):
    if name == "read_engine":
        return _get_read_engine()
    raise AttributeError(name)


@contextmanager
def readonly_connection(timeout_s: int | None = None) -> Iterator:
    """Yield a connection in a read-only transaction that always rolls back.

    Combined with the SELECT-only DB user, this is belt-and-braces: even
    a SELECT with side effects cannot commit anything.
    """
    settings = get_settings()
    ms = int((timeout_s if timeout_s is not None else settings.query_timeout_s) * 1000)
    with _get_read_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text(f"SET LOCAL statement_timeout = {ms:d}"))
        try:
            yield conn
        finally:
            conn.rollback()
