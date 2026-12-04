"""Centralised application settings, loaded from environment variables.

Uses pydantic-settings so we get type coercion, defaults, and a single
source of truth that's easy to override in Docker / CI.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- LLM (Google Gemini) ---
    gemini_api_key: str = Field(default="", validation_alias="GEMINI_API_KEY")
    # Model IDs change often: copy the current one from Google AI Studio.
    gemini_model:   str = Field(default="gemini-3.6-flash", validation_alias="GEMINI_MODEL")

    # --- Database ---
    # The app only ever connects as the SELECT-only role. Schema
    # introspection uses it too, so no superuser credential is needed here.
    database_url: str = Field(
        default="postgresql+psycopg2://readonly_user:readonly_dev_only@localhost:5432/shop",
        validation_alias="DATABASE_URL",
    )

    # --- Guardrails ---
    max_rows:            int = Field(default=1000,    validation_alias="MAX_ROWS")
    max_subquery_depth:  int = Field(default=3,       validation_alias="MAX_SUBQUERY_DEPTH")
    max_explain_rows:    int = Field(default=1_000_000, validation_alias="MAX_EXPLAIN_ROWS")
    query_timeout_s:     int = Field(default=10,      validation_alias="QUERY_TIMEOUT_S")

    # --- API ---
    api_host:  str = Field(default="0.0.0.0", validation_alias="API_HOST")
    api_port:  int = Field(default=8000,      validation_alias="API_PORT")
    log_level: str = Field(default="INFO",    validation_alias="LOG_LEVEL")

    # --- API security ---
    # Empty api_key disables auth (local experiments only; a warning is logged).
    api_key:               str = Field(default="", validation_alias="API_KEY")
    cors_origins:          str = Field(default="http://localhost:8501", validation_alias="CORS_ORIGINS")
    rate_limit_per_minute: int = Field(default=20, validation_alias="RATE_LIMIT_PER_MINUTE")

    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
