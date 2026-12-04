"""Guardrail unit tests.

These run without a live database — they exercise the parser/AST
checks only. The EXPLAIN cost gate has its own integration test
that requires Postgres.
"""
from __future__ import annotations

import pytest

from app.sql.guardrails import (
    GuardrailViolation,
    apply_guardrails,
)
from app.sql.validator import SqlSyntaxError


# --------------------------------------------------------------------- #
# Happy paths                                                           #
# --------------------------------------------------------------------- #
def test_basic_select_passes() -> None:
    res = apply_guardrails("SELECT * FROM customers LIMIT 50")
    assert "STATEMENT_TYPE" in res.rules_passed
    assert "FORBIDDEN_KEYWORD" in res.rules_passed
    assert "SUBQUERY_DEPTH" in res.rules_passed
    assert "LIMIT_ENFORCED" in res.rules_passed
    assert "limit 50" in res.safe_sql.lower()


def test_cte_passes() -> None:
    sql = """
        WITH recent AS (SELECT * FROM orders WHERE order_date >= DATE '2025-01-01')
        SELECT COUNT(*) FROM recent LIMIT 10
    """
    res = apply_guardrails(sql)
    assert "STATEMENT_TYPE" in res.rules_passed


def test_missing_limit_is_added() -> None:
    res = apply_guardrails("SELECT * FROM customers")
    assert "limit" in res.safe_sql.lower()
    assert any("LIMIT" in w for w in res.warnings)


def test_oversized_limit_is_clamped() -> None:
    res = apply_guardrails("SELECT * FROM customers LIMIT 1000000")
    assert "limit 1000" in res.safe_sql.lower()
    assert any("clamped" in w.lower() for w in res.warnings)


# --------------------------------------------------------------------- #
# Forbidden keywords                                                    #
# --------------------------------------------------------------------- #
@pytest.mark.parametrize("sql", [
    "DROP TABLE customers",
    "DELETE FROM customers",
    "UPDATE customers SET email = 'x'",
    "INSERT INTO customers VALUES (1)",
    "TRUNCATE TABLE order_items",
    "ALTER TABLE orders ADD COLUMN x INT",
    "GRANT SELECT ON customers TO public",
    "REVOKE ALL ON customers FROM readonly_user",
    "VACUUM customers",
    "COPY customers TO '/tmp/dump.csv'",
])
def test_destructive_statements_blocked(sql: str) -> None:
    with pytest.raises((GuardrailViolation, SqlSyntaxError)):
        apply_guardrails(sql)


def test_keywords_inside_string_literals_do_not_block() -> None:
    # A string literal can't execute anything in Postgres (dynamic-SQL
    # helpers like query_to_xml are blocked by FORBIDDEN_FUNCTION), so
    # keyword matching only looks at real SQL tokens. This avoids false
    # blocks on ordinary values such as 'do not ship'.
    res = apply_guardrails("SELECT 'DROP TABLE customers' AS x")
    assert "FORBIDDEN_KEYWORD" in res.rules_passed
    res = apply_guardrails("SELECT * FROM orders WHERE status <> 'do not ship' LIMIT 5")
    assert "FORBIDDEN_KEYWORD" in res.rules_passed


def test_keyword_hidden_in_comment_is_ignored_but_real_keyword_blocks() -> None:
    apply_guardrails("SELECT 1 AS x -- DROP TABLE customers")
    with pytest.raises((GuardrailViolation, SqlSyntaxError)):
        apply_guardrails("SELECT 1 /* harmless */ ; DROP TABLE customers")


# --------------------------------------------------------------------- #
# Dangerous functions, system catalogs, SELECT INTO, row locks          #
# --------------------------------------------------------------------- #
@pytest.mark.parametrize("sql", [
    "SELECT pg_sleep(30)",
    "SELECT set_config('statement_timeout', '0', false)",
    "SELECT current_setting('data_directory')",
    "SELECT pg_advisory_lock(42)",
    "SELECT pg_terminate_backend(123)",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT * FROM pg_ls_dir('.') AS f",
    "SELECT lo_import('/etc/passwd')",
    "SELECT nextval('orders_order_id_seq')",
    "SELECT version()",
    "SELECT query_to_xml('DELETE FROM customers', true, true, '')",
    "SELECT PG_CATALOG.PG_SLEEP(1)",
])
def test_dangerous_functions_blocked(sql: str) -> None:
    with pytest.raises(GuardrailViolation) as info:
        apply_guardrails(sql)
    assert info.value.rule in {"FORBIDDEN_FUNCTION", "FORBIDDEN_KEYWORD"}


@pytest.mark.parametrize("sql", [
    "SELECT rolname, rolsuper FROM pg_roles",
    "SELECT * FROM pg_catalog.pg_user",
    "SELECT query FROM pg_stat_activity",
    "SELECT table_name FROM information_schema.tables",
    'SELECT * FROM "pg_catalog"."pg_authid"',
])
def test_system_catalogs_blocked(sql: str) -> None:
    with pytest.raises(GuardrailViolation) as info:
        apply_guardrails(sql)
    assert info.value.rule == "SYSTEM_CATALOG"


def test_select_into_blocked() -> None:
    with pytest.raises(GuardrailViolation) as info:
        apply_guardrails("SELECT * INTO stolen FROM customers")
    assert info.value.rule == "STATEMENT_TYPE"


def test_row_locking_blocked() -> None:
    with pytest.raises(GuardrailViolation) as info:
        apply_guardrails("SELECT * FROM orders FOR UPDATE")
    assert info.value.rule == "STATEMENT_TYPE"


def test_common_analytics_functions_still_allowed() -> None:
    sql = """
        SELECT date_trunc('month', order_date) AS m,
               COUNT(*), ROUND(AVG(total_amount)::numeric, 2),
               COALESCE(MAX(shipping_country), 'n/a'),
               EXTRACT(YEAR FROM order_date) AS y
        FROM orders
        GROUP BY 1, 5
        ORDER BY 1
        LIMIT 12
    """
    res = apply_guardrails(sql)
    assert {"FORBIDDEN_FUNCTION", "SYSTEM_CATALOG"} <= set(res.rules_passed)


def test_max_plan_rows_checks_every_node() -> None:
    from app.sql.guardrails import _max_plan_rows

    plan = {"Plan Rows": 1, "Plans": [{"Plan Rows": 50_000_000, "Plans": [{"Plan Rows": 10}]}]}
    assert _max_plan_rows(plan) == 50_000_000


# --------------------------------------------------------------------- #
# Multi-statement / syntax                                              #
# --------------------------------------------------------------------- #
def test_multiple_statements_rejected() -> None:
    with pytest.raises(SqlSyntaxError):
        apply_guardrails("SELECT 1; SELECT 2")


def test_empty_sql_rejected() -> None:
    with pytest.raises(SqlSyntaxError):
        apply_guardrails("")


def test_garbage_rejected() -> None:
    with pytest.raises((SqlSyntaxError, GuardrailViolation)):
        apply_guardrails("not even close to sql")


# --------------------------------------------------------------------- #
# Subquery depth                                                        #
# --------------------------------------------------------------------- #
def test_subquery_depth_within_limit_passes() -> None:
    sql = """
        SELECT *
        FROM (SELECT customer_id FROM (SELECT * FROM customers) inner1) outer1
        LIMIT 10
    """
    apply_guardrails(sql)  # depth 3, default limit 3 — OK


def test_subquery_depth_over_limit_blocked() -> None:
    sql = """
        SELECT *
        FROM (
            SELECT *
            FROM (
                SELECT *
                FROM (
                    SELECT * FROM customers
                ) a
            ) b
        ) c
        LIMIT 10
    """
    with pytest.raises(GuardrailViolation) as info:
        apply_guardrails(sql)
    assert info.value.rule == "SUBQUERY_DEPTH"
