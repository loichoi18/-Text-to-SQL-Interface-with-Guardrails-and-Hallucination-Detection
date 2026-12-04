"""Thin Google Gemini client wrapper with structured-output helpers.

We use Gemini's structured output (`response_mime_type="application/json"`
plus a JSON schema) so the rest of the pipeline gets back a typed object
instead of having to parse free text. The JSON is validated again with
pydantic, so a malformed answer fails loudly instead of flowing on.

Rate limits: the Gemini free tier allows only a handful of requests per
minute. The SDK is configured to retry 429 / 5xx responses with
exponential backoff, so short bursts (a query plus its validation calls,
or the eval runner) slow down instead of failing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.config import get_settings


class GeneratedSQL(BaseModel):
    """Structured output we expect from the LLM for SQL generation."""
    sql: str = Field(description="The SQL query. SELECT or WITH only. No semicolons.")
    explanation: str = Field(description="One-paragraph natural-language explanation of what the SQL does.")
    confidence: float = Field(ge=0.0, le=1.0, description="Self-assessed confidence 0.0-1.0.")
    tables_used: list[str] = Field(default_factory=list, description="Tables touched by the query.")
    columns_used: list[str] = Field(default_factory=list, description="Columns referenced (table.column form).")
    is_ambiguous: bool = Field(default=False, description="True if the question has multiple plausible interpretations.")
    interpretations: list[str] = Field(
        default_factory=list,
        description="If ambiguous, the candidate interpretations the LLM considered.",
    )


# JSON schema for Gemini structured output. Mirrors GeneratedSQL.
GENERATE_SQL_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sql":             {"type": "string", "description": "SELECT or WITH query only, no semicolons."},
        "explanation":     {"type": "string"},
        "confidence":      {"type": "number", "minimum": 0, "maximum": 1},
        "tables_used":     {"type": "array", "items": {"type": "string"}},
        "columns_used":    {"type": "array", "items": {"type": "string"}},
        "is_ambiguous":    {"type": "boolean"},
        "interpretations": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["sql", "explanation", "confidence", "tables_used"],
}

# Retry rate-limited (429) and transient server errors with backoff.
_RETRY = types.HttpRetryOptions(
    attempts=6,
    initial_delay=2.0,
    max_delay=60.0,
    exp_base=2.0,
    http_status_codes=[429, 500, 502, 503, 504],
)


@dataclass
class LLMClient:
    api_key: str = field(repr=False)
    model:   str
    _client: Any = field(default=None, repr=False)  # repr=False keeps the key out of logs

    def __post_init__(self) -> None:
        if self._client is None:
            self._client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(retry_options=_RETRY, timeout=120_000),
            )

    @classmethod
    def from_settings(cls) -> "LLMClient":
        s = get_settings()
        if not s.gemini_api_key:
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Create a key in Google AI Studio "
                "and add it to your .env."
            )
        return cls(api_key=s.gemini_api_key, model=s.gemini_model)

    # ------------------------------------------------------------------ #
    # Structured generation                                              #
    # ------------------------------------------------------------------ #
    def generate_sql(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> GeneratedSQL:
        """Call Gemini and force a JSON answer that matches GENERATE_SQL_JSON_SCHEMA.

        max_tokens is generous because on Gemini "thinking" models the
        reasoning tokens count towards the output budget.
        """
        resp = self._client.models.generate_content(
            model=self.model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                temperature=temperature,
                max_output_tokens=max_tokens,
                response_mime_type="application/json",
                response_json_schema=GENERATE_SQL_JSON_SCHEMA,
            ),
        )
        text = (resp.text or "").strip()
        if not text:
            raise RuntimeError("Gemini returned an empty response (possibly blocked by safety filters).")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Gemini did not return valid JSON for the SQL answer.") from exc
        return GeneratedSQL(**payload)

    # ------------------------------------------------------------------ #
    # Free-text generation (for back-translation)                        #
    # ------------------------------------------------------------------ #
    def generate_text(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> str:
        resp = self._client.models.generate_content(
            model=self.model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                temperature=temperature,
                max_output_tokens=max_tokens,
            ),
        )
        return (resp.text or "").strip()
