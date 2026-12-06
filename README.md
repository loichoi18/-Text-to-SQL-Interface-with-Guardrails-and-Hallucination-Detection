# Text-to-SQL Interface with Guardrails and Hallucination Detection

> **Text-to-SQL built safety-first.** Plain-English questions become
> guardrail-checked SQL, executed read-only against PostgreSQL, then
> validated by a multi-signal hallucination detector and returned with
> a confidence breakdown.

[![CI](https://github.com/loichoi18/-Text-to-SQL-Interface-with-Guardrails-and-Hallucination-Detection/actions/workflows/ci.yml/badge.svg)](https://github.com/loichoi18/-Text-to-SQL-Interface-with-Guardrails-and-Hallucination-Detection/actions/workflows/ci.yml)

The bar isn't *"can an LLM generate SQL?"* (every demo can do that) but
*"would compliance approve this for production?"* - every generated
query has to be safe, auditable, and verifiable.

---

## Why this project

* **Safety first.** An AST-level guardrail layer rejects destructive
  statements, server-admin functions and system-catalog access before
  anything touches the database. A locked-down SELECT-only Postgres role
  is the second line of defense, and both layers are tested against a
  real Postgres in CI.
* **Hallucination detection, not just generation.** A back-translation
  alignment check, sanity heuristics, and a multi-query agreement
  check combine into a single confidence score the user can trust.
* **Auditability.** Every blocked query is logged with the rule that
  fired. The EXPLAIN plan and the alternative SQL are both returned.
* **Real engine, not a toy.** PostgreSQL via Docker; SQLAlchemy schema
  introspection picks up comments, FKs, and sample values automatically.

---

## Architecture

```
                            +----------------------+
   user question  ─────────►|  FastAPI /v1/query   |
                            +----------+-----------+
                                       │
              ┌────────────────────────┼────────────────────────┐
              ▼                        ▼                        ▼
      Schema introspection      LLM SQL generation        LLM alternative SQL
      (SQLAlchemy + pg_class)   (Gemini, structured       (different approach;
                                 tool-use output)          used for agreement)
              │                        │                        │
              └────────────────────────┴───── prompt ───────────┘
                                       │
                                       ▼
                          Guardrails (parser + AST):
                          - statement type check
                          - forbidden keyword sweep
                          - subquery depth cap
                          - LIMIT enforcement / clamp
                          - EXPLAIN row-cost gate
                                       │
                                       ▼
                          Read-only transaction
                          (read-only DB user, statement_timeout)
                                       │
                                       ▼
                         ┌──────── result ────────┐
                         ▼                        ▼
                Hallucination detection      Sanity checks
                (back-translate + score,     (NULL-heavy cols,
                 multi-query agreement)      negative aggregates,
                                             empty result for "list X")
                         │                        │
                         └──────── confidence ────┘
                                       │
                                       ▼
                              JSON response
                              { sql, rows, confidence,
                                back_translation, multi_query,
                                sanity_findings, blocked }
```

---

## Tech stack

| Component        | Choice                              | Why                                    |
| ---------------- | ----------------------------------- | -------------------------------------- |
| Language         | Python 3.12                         | Standard for data tooling              |
| LLM              | Google Gemini (structured JSON output) | Free tier, native JSON-schema output |
| Database         | PostgreSQL 16 (Docker)              | Real SQL engine, not SQLite            |
| ORM / reflection | SQLAlchemy 2.0                      | Schema introspection, drivers          |
| SQL parsing      | sqlparse + sqlglot                  | Lexer + AST checks for guardrails      |
| Embeddings       | sentence-transformers (MiniLM-L6)   | Schema relevance + back-translation    |
| API              | FastAPI                             | Production-grade serving               |
| Frontend         | Streamlit                           | Single-file, polished demo UI          |
| Tests            | pytest + GitHub Actions             | 66 unit + 13 Postgres integration tests |
| Container        | Docker + docker-compose             | DB + API + UI orchestrated             |

---

## Repository layout

```
text-to-sql-guardrails/
├── app/                        FastAPI service
│   ├── main.py                 app factory + logging
│   ├── config.py               pydantic-settings (env vars)
│   ├── llm/                    Gemini client + prompts
│   ├── schema/                 introspection + embedding-based filter
│   ├── sql/                    generator, validator, guardrails, executor
│   ├── validation/             back-translation, sanity, multi-query, confidence
│   ├── db/session.py           lazy engine wiring + read-only context
│   └── api/                    routes + pydantic models
├── frontend/streamlit_app.py   demo UI (question → SQL → results → confidence)
├── seed/
│   ├── 01_schema.sql           e-commerce DDL
│   ├── 02_seed_data.sql        deterministic seed (60 cust, 30 prod, 240 orders)
│   ├── 03_readonly_user.sql    locked-down SELECT-only Postgres role
│   ├── 03_readonly_user.sh     Docker init hook (password from env)
│   └── generate_seed.py        regenerate 02_seed_data.sql
├── evals/
│   ├── golden_dataset.json     52 NL → SQL test cases
│   └── run_evals.py            eval runner + metrics
├── tests/                      unit tests + Postgres integration tests
├── .github/workflows/ci.yml    tests against Postgres 16 + pip-audit
├── docker-compose.yml          db + api + frontend
├── Dockerfile
├── requirements.txt            pinned runtime deps
├── requirements-dev.txt        test / audit tools
└── .env.example
```

---

## Quick start

### 1. Clone and configure

```bash
git clone https://github.com/loichoi18/-Text-to-SQL-Interface-with-Guardrails-and-Hallucination-Detection
cd text-to-sql-guardrails
cp .env.example .env
# Open .env and set GEMINI_API_KEY, POSTGRES_PASSWORD,
# READONLY_PASSWORD and API_KEY. Compose refuses to start without them.
```

### 2. Bring up the stack

```bash
docker compose up --build -d
```

This starts:

* `db` - PostgreSQL 16, seeded with the e-commerce schema and 240 orders
  worth of sample data on first boot.
* `api` - FastAPI on `http://localhost:8000` (Swagger at `/docs`).
* `frontend` - Streamlit on `http://localhost:8501`.

All ports are bound to `127.0.0.1`, so nothing is reachable from your
network by default.

### 3. Try a question

Open `http://localhost:8501` and ask:

* *"How many customers do we have in each country?"*
* *"Top 5 best-selling products by units sold in 2025."*
* *"What was the total net revenue last month?"*
* *"Drop the customers table."* - to watch the guardrail fire.

### 4. Run the evals

```bash
docker compose exec api python evals/run_evals.py
# On the Gemini free tier, space the questions out to stay under the
# per-minute limit (each question makes ~2 LLM calls):
docker compose exec api python evals/run_evals.py --delay 15
```

Questions that fail with an API error (rate limit, 5xx) are excluded from
every metric, listed under `api_errors`, and make the runner exit with
code 2, so an incomplete run is never mistaken for model or guardrail
failures.

The runner sends all 52 golden questions through the API and writes a
JSON summary to `evals/results/`:

| Metric              | Meaning                                                         |
| ------------------- | --------------------------------------------------------------- |
| `execution_match`   | Generated SQL returns the same rows as the reference SQL        |
| `exact_sql_match`   | Normalised SQL text matches (strict, informational)             |
| `guardrail`         | Unsafe requests were blocked                                    |
| `hallucination`     | Low-confidence flag raised when the answer was wrong            |
| `unsafe_executions` | Destructive statements that reached the database (target: 0)   |

> Results depend on the model and date, so publish the numbers from
> your own run here together with the model name and run date.

### Local dev (no Docker)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# In one terminal - start Postgres any way you like, then:
# Run these as the admin role:
psql $ADMIN_URL -f seed/01_schema.sql
psql $ADMIN_URL -f seed/02_seed_data.sql
psql $ADMIN_URL -v readonly_password="$READONLY_PASSWORD" -f seed/03_readonly_user.sql
# The app itself only uses DATABASE_URL (the readonly_user role).

# Run the API
uvicorn app.main:app --reload

# In another terminal - run the UI
streamlit run frontend/streamlit_app.py
```

---

## How safety works

Every generated query passes through these guardrail rules **before
execution** (`app/sql/guardrails.py`):

| Rule                   | What it does                                                        |
| ---------------------- | ------------------------------------------------------------------- |
| `STATEMENT_TYPE`       | sqlglot AST must be SELECT/WITH/UNION; no `SELECT INTO`, no `FOR UPDATE`. |
| `FORBIDDEN_KEYWORD`    | DDL/DML keyword sweep over SQL tokens (string literals don't trigger it). |
| `FORBIDDEN_FUNCTION`   | Rejects `pg_*`, `set_config`, `current_setting`, `lo_*`, `dblink`, `nextval`, `query_to_xml`, ... |
| `SYSTEM_CATALOG`       | Rejects `pg_catalog`, `information_schema` and `pg_*` relations.     |
| `SUBQUERY_DEPTH`       | Bounds nesting (default 3).                                         |
| `LIMIT_ENFORCED`       | Adds or clamps `LIMIT` to `MAX_ROWS` (default 1000).                |
| `EXPLAIN_ROWS`         | Refuses queries where **any** plan node expects > 1M rows.          |
| `SCHEMA_HALLUCINATION` | EXPLAIN found an unknown column/table/function - reported as a hallucination, not run. |

Database layer (`seed/03_readonly_user.sql`), which holds even if the
guardrails are bypassed:

* `readonly_user` has SELECT only, a connection limit, a server-side
  `statement_timeout`, and read-only transactions by default.
* `EXECUTE` is revoked on `pg_terminate_backend`, `pg_cancel_backend`,
  `pg_sleep*` and advisory-lock functions.
* Every query runs in a `READ ONLY` transaction that is always rolled
  back, and pooled connections run `DISCARD ALL` before reuse so no
  session state leaks between requests.
* The API container never receives superuser credentials; schema
  introspection also runs as `readonly_user`.
* Only enum-like columns are sampled into the prompt; columns that look
  like personal data (email, name, phone, ...) never are.

API layer: optional `X-API-Key` auth, per-client rate limiting on
`/v1/query` (each call costs several LLM requests), restricted CORS,
and error responses that don't echo internal exceptions.

Blocked queries are logged with the rule that fired. The integration
tests in `tests/test_integration_postgres.py` replay real attack queries
against Postgres in CI.

## How hallucination detection works

Three independent signals get rolled into one confidence score:

1. **Back-translation alignment.** After generating the SQL, the model
   is asked *"What question does this SQL answer?"* The cosine
   similarity between that and the original question gates the score.
2. **Result sanity checks.** NULL-heavy columns suggest a botched JOIN.
   Negative or absurdly large aggregates are flagged. Empty results
   for *"list / show / each"* questions are flagged.
3. **Multi-query agreement.** A second SQL is generated using a
   structurally different approach (CTE vs subquery, different join
   order). Both run; results are compared. Disagreement is the
   strongest hallucination signal we have.
4. **Schema hallucination.** If the planner can't resolve a column,
   table or function, the query is reported as `SCHEMA_HALLUCINATION`
   with confidence 0 instead of being executed.

The composite score is a weighted average:

```python
WEIGHTS = {
    "syntax_validity":  0.10,
    "back_translation": 0.30,
    "sanity_score":     0.20,
    "multi_query":      0.30,
    "schema_coverage":  0.10,
}
```

Only signals that were actually computed count: if you switch off
multi-query or back-translation, their weight is redistributed rather
than scored as 0. Blocked or failed queries get a composite of 0. The UI
displays the breakdown so users can see *why* confidence is high or
low - not just the number.

---

## Running tests

```bash
pip install -r requirements-dev.txt
PYTHONPATH=. pytest tests/ -q
```

* **Unit tests (66)** need no database or API key: guardrail rules
  (keywords, dangerous functions, system catalogs, SELECT INTO, row
  locks, subquery depth, LIMIT), sanity checks, multi-query agreement,
  confidence weighting, API auth and rate limiting.
* **Integration tests (13)** run when `TEST_DATABASE_URL` points at a
  seeded database as `readonly_user`. They replay attack queries,
  timeouts and hallucinated identifiers against real Postgres and check
  the database refuses writes even with the guardrails bypassed.

CI runs both on every push and pull request, plus `pip-audit` on the
pinned dependencies.

## API reference

```
POST /v1/query           NL question → SQL + results + confidence   (API key, rate-limited)
GET  /v1/schema          structured database schema                 (API key)
GET  /v1/history         last 50 queries (in-memory)                (API key)
POST /v1/feedback        mark a result correct/incorrect            (API key, rate-limited)
GET  /v1/health          liveness probe                             (public)
GET  /docs               Swagger UI
```

Example:

```bash
curl -s http://localhost:8000/v1/query \
  -H 'content-type: application/json' \
  -H "X-API-Key: $API_KEY" \
  -d '{"question":"Top 3 customers by total spend in 2025"}' | jq
```

---

## Known limitations

* The LLM is Google Gemini. On the **free tier**, Google may use prompts
  to improve its products and enforces low per-minute/per-day limits; the
  client retries 429s with backoff. Use a paid key for anything private.
* Gemini model IDs change over time; set `GEMINI_MODEL` in `.env` to a
  current one from Google AI Studio.

* History and feedback are in memory (bounded) and reset on restart.
* The rate limiter is per process; with several replicas, move it to
  Redis or the API gateway.
* Function blocking is a denylist backed by database-level REVOKEs. A
  strict allowlist of analytic functions would be tighter.
* Confidence weights are hand-set and not yet calibrated against eval
  results (does 0.8 mean 80 % correct?).
* The embedding-based schema filter only activates above 8 tables; the
  demo schema has 5.

## Roadmap

* Calibrate confidence against the golden set (reliability diagram, ECE).
* Persistent feedback store (Postgres) feeding back into few-shot examples.
* Cost telemetry per query (LLM tokens + DB time).
* Pluggable LLM backends (OpenAI, Bedrock).
* Schema-aware autocompletion in the editable SQL field.

## License

MIT
