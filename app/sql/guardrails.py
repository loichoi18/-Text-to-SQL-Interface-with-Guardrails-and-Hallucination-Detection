"""Guardrail middleware: block destructive operations BEFORE execution.

Layered defenses, top-down:
  1. Statement type check  — only SELECT / WITH allowed; no SELECT INTO,
     no row-locking clauses (FOR UPDATE / FOR SHARE).
  2. Forbidden token sweep — DDL/DML keywords kill the query even if
     the parser misclassifies them. Runs on SQL tokens, so words inside
     string literals ('do not ship') don't trigger false blocks.
  3. Dangerous functions   — server-admin and side-effect functions
     (pg_*, set_config, dblink, lo_*, nextval, ...) are rejected.
  4. System catalogs       — pg_catalog / information_schema / pg_* tables
     are rejected; the LLM only needs the application schema.
  5. Subquery depth check  — bounds prompt-engineered nesting attacks
     and accidental N^k blowups.
  6. LIMIT enforcement     — if the LLM forgot one, we add it.
  7. EXPLAIN cost gate     — refuse queries where any plan node is
     expected to produce more than max_explain_rows. Identifiers the
     planner can't resolve are reported as SCHEMA_HALLUCINATION.

Every blocked query gets logged with the rule that fired so security
review can audit them.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Iterable

import sqlglot
import sqlparse
from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.config import get_settings
from app.sql.validator import ParsedSQL, SqlSyntaxError, parse_sql

log = logging.getLogger("guardrails")


# Tokens that should never appear in a generated query, regardless of
# what the parser says. Matched as whole words, case-insensitive.
FORBIDDEN_KEYWORDS = (
    "INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT",
    "DROP", "TRUNCATE", "ALTER", "CREATE", "GRANT", "REVOKE",
    "VACUUM", "ANALYZE", "REINDEX", "CLUSTER",
    "COPY",  # Postgres COPY can read/write to the filesystem.
    "CALL", "DO",  # stored-proc invocation, anonymous code blocks.
)

# Function names (lower-case) a generated query must never call. Anything
# starting with one of the prefixes is rejected too. This sits on top of the
# database-level REVOKEs in seed/03_readonly_user.sql.
FORBIDDEN_FUNCTION_PREFIXES = ("pg_", "lo_", "dblink", "txid_", "inet_")
FORBIDDEN_FUNCTIONS = frozenset({
    "set_config", "current_setting", "version",
    "nextval", "setval", "currval", "lastval",
    "query_to_xml", "query_to_xml_and_xmlschema", "query_to_xmlschema",
    "table_to_xml", "table_to_xml_and_xmlschema", "cursor_to_xml",
    "database_to_xml", "schema_to_xml", "copy",
})

# Schemas / relation prefixes that expose server internals (roles, other
# sessions' queries, settings). Generated queries only need app tables.
FORBIDDEN_SCHEMAS = frozenset({"pg_catalog", "information_schema", "pg_toast"})
FORBIDDEN_TABLE_PREFIXES = ("pg_",)

# Postgres SQLSTATEs that mean "the query references something that does not
# exist" — the classic text-to-SQL hallucination.
_HALLUCINATION_SQLSTATES = {
    "42703": "unknown column",
    "42P01": "unknown table",
    "42883": "unknown function or operator signature",
}

# Token types whose text must not be scanned for keywords.
_NON_KEYWORD_TOKEN_TYPES = {
    name for name in (
        "STRING", "NATIONAL_STRING", "RAW_STRING", "BIT_STRING", "HEX_STRING",
        "BYTE_STRING", "HEREDOC_STRING", "UNICODE_STRING", "IDENTIFIER",
    )
}

# Allowed top-level statement types. sqlglot expression class names.
_ALLOWED_TOP_LEVEL = {"Select", "Subquery", "Union", "Intersect", "Except", "With"}


class GuardrailViolation(Exception):
    """Raised when a generated query fails any guardrail rule."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(f"[{rule}] {message}")
        self.rule = rule
        self.message = message


@dataclass
class GuardrailResult:
    """Result of running a query through the guardrails."""
    safe_sql: str
    parsed: ParsedSQL
    warnings: list[str] = field(default_factory=list)
    rules_passed: list[str] = field(default_factory=list)


# --------------------------------------------------------------------- #
# Individual rules                                                      #
# --------------------------------------------------------------------- #
def _check_statement_type(parsed: ParsedSQL) -> None:
    expr_name = type(parsed.ast).__name__
    if expr_name not in _ALLOWED_TOP_LEVEL:
        raise GuardrailViolation(
            "STATEMENT_TYPE",
            f"Top-level statement must be SELECT/WITH/UNION; got {expr_name}.",
        )
    # If it's a CTE wrapper, the inner expression must also be a SELECT-shape.
    if expr_name == "With":
        inner = parsed.ast.this
        if type(inner).__name__ not in _ALLOWED_TOP_LEVEL:
            raise GuardrailViolation(
                "STATEMENT_TYPE",
                f"CTE body must be SELECT/UNION; got {type(inner).__name__}.",
            )
    for select in parsed.ast.find_all(sqlglot.expressions.Select):
        if select.args.get("into"):
            raise GuardrailViolation("STATEMENT_TYPE", "SELECT INTO creates a table and is not allowed.")
        if select.args.get("locks"):
            raise GuardrailViolation("STATEMENT_TYPE", "Row-locking clauses (FOR UPDATE/SHARE) are not allowed.")


_FORBIDDEN_RE = re.compile(
    r"\b(?:" + "|".join(FORBIDDEN_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def _strip_comments(sql: str) -> str:
    return sqlparse.format(sql, strip_comments=True)


def _code_tokens(sql: str) -> str:
    """Return the SQL with comments, string literals and quoted identifiers
    removed, so keyword matching only sees actual SQL code."""
    try:
        tokens = sqlglot.Dialect.get_or_raise("postgres").tokenize(sql)
    except Exception:
        # If tokenizing fails, fall back to the stricter whole-text scan.
        return _strip_comments(sql)
    return " ".join(t.text for t in tokens if t.token_type.name not in _NON_KEYWORD_TOKEN_TYPES)


def _check_forbidden_keywords(parsed: ParsedSQL) -> None:
    match = _FORBIDDEN_RE.search(_code_tokens(parsed.raw))
    if match:
        raise GuardrailViolation(
            "FORBIDDEN_KEYWORD",
            f"Query contains forbidden keyword: {match.group(0).upper()}.",
        )


def _function_names(func: sqlglot.expressions.Func) -> set[str]:
    """Names a function node can go by: sqlglot's own name and the name it
    renders to in Postgres SQL (what the server will actually execute).
    Checking both keeps the rule stable across sqlglot versions, which
    turn more and more functions into typed nodes (e.g. version() ->
    CurrentVersion)."""
    names: set[str] = set()
    if isinstance(func, sqlglot.expressions.Anonymous):
        names.add(str(func.name).lower())
    else:
        names.add(func.sql_name().lower())
    try:
        rendered = func.sql(dialect="postgres")
        names.add(rendered.split("(", 1)[0].strip().strip('"').lower())
    except Exception:
        pass
    return {n for n in names if n}


def _check_functions(parsed: ParsedSQL) -> None:
    for func in parsed.ast.find_all(sqlglot.expressions.Func):
        for name in _function_names(func):
            if name in FORBIDDEN_FUNCTIONS or name.startswith(FORBIDDEN_FUNCTION_PREFIXES):
                raise GuardrailViolation(
                    "FORBIDDEN_FUNCTION",
                    f"Function {name}() is not allowed in generated queries.",
                )


def _check_system_catalogs(parsed: ParsedSQL) -> None:
    for table in parsed.ast.find_all(sqlglot.expressions.Table):
        schema = (table.db or "").lower()
        name = (table.name or "").lower()
        if schema in FORBIDDEN_SCHEMAS or name.startswith(FORBIDDEN_TABLE_PREFIXES):
            shown = f"{schema}.{name}" if schema else name
            raise GuardrailViolation(
                "SYSTEM_CATALOG",
                f"Access to system catalog {shown} is not allowed.",
            )


def _max_subquery_depth(expr: sqlglot.expressions.Expression) -> int:
    """Return the maximum SELECT nesting depth in `expr`.

    A bare `SELECT ... FROM t` has depth 1. A query with one subquery
    has depth 2, etc.
    """
    def walk(node: sqlglot.expressions.Expression, depth_so_far: int) -> int:
        is_select = isinstance(node, sqlglot.expressions.Select)
        new_depth = depth_so_far + 1 if is_select else depth_so_far
        max_child = new_depth
        for child in node.args.values():
            children = child if isinstance(child, list) else [child]
            for c in children:
                if isinstance(c, sqlglot.expressions.Expression):
                    max_child = max(max_child, walk(c, new_depth))
        return max_child

    return walk(expr, 0)


def _check_subquery_depth(parsed: ParsedSQL, *, limit: int) -> None:
    depth = _max_subquery_depth(parsed.ast)
    if depth > limit:
        raise GuardrailViolation(
            "SUBQUERY_DEPTH",
            f"Subquery depth {depth} exceeds limit {limit}.",
        )


def _enforce_limit(parsed: ParsedSQL, *, max_rows: int) -> tuple[str, list[str]]:
    """Add a LIMIT to the outer SELECT if missing or oversized."""
    expr = parsed.ast
    warnings: list[str] = []

    # Find the outer SELECT we should attach LIMIT to. For SET ops
    # (UNION/INTERSECT/EXCEPT) sqlglot lets us call .limit() on the
    # whole thing.
    target = expr
    if isinstance(expr, sqlglot.expressions.With):
        target = expr.this  # the SELECT/UNION inside the WITH

    existing = target.args.get("limit") if hasattr(target, "args") else None

    if existing is None:
        new_expr = expr.copy()
        if isinstance(new_expr, sqlglot.expressions.With):
            new_expr.set("this", new_expr.this.limit(max_rows))
        else:
            new_expr = new_expr.limit(max_rows)
        warnings.append(f"No LIMIT in query; added LIMIT {max_rows}.")
        return new_expr.sql(dialect="postgres"), warnings

    # If the LLM specified a literal LIMIT > max_rows, clamp it.
    try:
        limit_expr = existing.expression
        if isinstance(limit_expr, sqlglot.expressions.Literal) and limit_expr.is_int:
            requested = int(limit_expr.this)
            if requested > max_rows:
                new_expr = expr.copy()
                if isinstance(new_expr, sqlglot.expressions.With):
                    new_expr.set("this", new_expr.this.limit(max_rows))
                else:
                    new_expr = new_expr.limit(max_rows)
                warnings.append(f"LIMIT {requested} clamped to {max_rows}.")
                return new_expr.sql(dialect="postgres"), warnings
    except Exception:
        # Be conservative: if we can't read the LIMIT, leave it alone.
        pass

    return parsed.raw, warnings


def db_error_message(exc: Exception) -> str:
    """First line of the database's own error, without SQLAlchemy noise
    (statement echo, parameters, documentation links)."""
    orig = getattr(exc, "orig", None)
    msg = str(getattr(orig, "pgerror", None) or orig or exc)
    first = msg.strip().splitlines()[0] if msg.strip() else type(exc).__name__
    return first.removeprefix("ERROR:").strip()[:300]


def _max_plan_rows(node: dict) -> int:
    """Largest 'Plan Rows' estimate of any node in an EXPLAIN JSON plan.

    Checking only the root is not enough: `SELECT count(*) FROM huge` has a
    root estimate of 1 row while the scan underneath reads millions.
    """
    rows = int(node.get("Plan Rows", 0) or 0)
    for child in node.get("Plans", []) or []:
        rows = max(rows, _max_plan_rows(child))
    return rows


def _check_explain_cost(conn: Connection, sql: str, *, max_rows: int) -> int:
    """Run EXPLAIN and refuse if any plan node expects too many rows.

    Returns the largest per-node row estimate. Raises GuardrailViolation if
    it exceeds `max_rows`, or if the planner cannot resolve the query.
    """
    try:
        rows = conn.execute(text(f"EXPLAIN (FORMAT JSON) {sql}")).fetchall()
    except Exception as exc:
        # If EXPLAIN fails, the query would fail too. Classify why, so a
        # made-up column or table shows up as a hallucination signal.
        sqlstate = getattr(getattr(exc, "orig", None), "pgcode", None)
        detail = db_error_message(exc)
        if sqlstate in _HALLUCINATION_SQLSTATES:
            raise GuardrailViolation(
                "SCHEMA_HALLUCINATION",
                f"Generated SQL references an {_HALLUCINATION_SQLSTATES[sqlstate]}: {detail}",
            ) from exc
        if sqlstate == "42501":
            raise GuardrailViolation("PERMISSION_DENIED", detail) from exc
        raise GuardrailViolation("EXPLAIN_FAILED", f"EXPLAIN failed: {detail}") from exc

    plan_rows = 0
    for r in rows:
        plan = r[0]
        if isinstance(plan, list) and plan:
            plan = plan[0]
        if isinstance(plan, dict) and "Plan" in plan:
            plan_rows = _max_plan_rows(plan["Plan"])
            break

    if plan_rows > max_rows:
        raise GuardrailViolation(
            "EXPLAIN_ROWS",
            f"Planner estimates a step producing {plan_rows:,} rows; limit is {max_rows:,}.",
        )
    return plan_rows


# --------------------------------------------------------------------- #
# Public entry point                                                    #
# --------------------------------------------------------------------- #
def apply_guardrails(
    sql: str,
    *,
    explain_conn: Connection | None = None,
    extra_rules: Iterable[callable] = (),
) -> GuardrailResult:
    """Run all guardrails on `sql`.

    `explain_conn` is the read-only DB connection to use for the EXPLAIN
    cost check. Pass None to skip it (used in unit tests).
    """
    s = get_settings()
    parsed = parse_sql(sql)
    rules_passed: list[str] = []
    warnings: list[str] = []

    _check_statement_type(parsed);   rules_passed.append("STATEMENT_TYPE")
    _check_forbidden_keywords(parsed); rules_passed.append("FORBIDDEN_KEYWORD")
    _check_functions(parsed);        rules_passed.append("FORBIDDEN_FUNCTION")
    _check_system_catalogs(parsed);  rules_passed.append("SYSTEM_CATALOG")
    _check_subquery_depth(parsed, limit=s.max_subquery_depth)
    rules_passed.append("SUBQUERY_DEPTH")

    safe_sql, lim_warnings = _enforce_limit(parsed, max_rows=s.max_rows)
    warnings.extend(lim_warnings)
    rules_passed.append("LIMIT_ENFORCED")

    if explain_conn is not None:
        _check_explain_cost(explain_conn, safe_sql, max_rows=s.max_explain_rows)
        rules_passed.append("EXPLAIN_ROWS")

    for rule in extra_rules:
        rule(parsed)

    log.info("guardrails passed", extra={
        "rules_passed": rules_passed,
        "warnings": warnings,
    })
    return GuardrailResult(safe_sql=safe_sql, parsed=parsed, warnings=warnings, rules_passed=rules_passed)


def explain_violation(exc: GuardrailViolation) -> str:
    """Human-readable explanation for the API response."""
    return f"Blocked by guardrail rule {exc.rule}: {exc.message}"


__all__ = [
    "GuardrailViolation",
    "GuardrailResult",
    "apply_guardrails",
    "explain_violation",
    "FORBIDDEN_KEYWORDS",
    "FORBIDDEN_FUNCTIONS",
    "SqlSyntaxError",
    "db_error_message",
]
