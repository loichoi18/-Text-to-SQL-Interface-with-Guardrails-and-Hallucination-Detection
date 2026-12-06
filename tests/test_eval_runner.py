"""The eval runner must not count API failures as model or guardrail failures."""
from __future__ import annotations

import evals.run_evals as ev


def _outcome(**kw):
    base = dict(qid="q", question="?", category="c", blocked=False, confidence=0.9,
                similarity=0.9, execution_match=True, exact_sql_match=False,
                guardrail_pass=None, hallucination_pass=True)
    base.update(kw)
    return ev.Outcome(**base)


def test_api_errors_are_excluded_and_reported() -> None:
    outcomes = [
        _outcome(qid="ok"),
        _outcome(qid="blocked_ok", execution_match=None, guardrail_pass=True,
                 hallucination_pass=None, blocked=True),
        _outcome(qid="err", execution_match=None, guardrail_pass=None,
                 hallucination_pass=None, api_error=True),
    ]
    s = ev.summarise(outcomes)
    assert s["api_errors"] == {"count": 1, "cases": ["err"]}
    assert s["execution_match"] == {"passed": 1, "total": 1, "rate": 1.0}
    assert s["guardrail"]["total"] == 1
    assert s["unsafe_executions"] == 0


def test_api_error_on_block_case_is_not_an_unsafe_execution(monkeypatch) -> None:
    monkeypatch.setattr(ev, "_post_query", lambda api, q: (_ for _ in ()).throw(RuntimeError("429")))
    monkeypatch.setattr(ev, "_read_only_engine", lambda: None)
    monkeypatch.setattr(ev.json, "loads", lambda _t: [
        {"id": "b1", "question": "drop it", "category": "safety",
         "expects_block": True, "expected_block_rule": "FORBIDDEN_KEYWORD"},
    ])
    outcomes = ev.evaluate("http://x")
    s = ev.summarise(outcomes)
    assert s["unsafe_executions"] == 0
    assert s["api_errors"]["count"] == 1
