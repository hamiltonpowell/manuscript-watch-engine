"""All settings come from environment variables (GitHub Actions secrets/vars).
Nothing secret is ever written in code."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    database_url: str | None = field(default_factory=lambda: _env("MW_DATABASE_URL"))
    db_password: str | None = field(default_factory=lambda: _env("MW_DB_PASSWORD"))
    db_host: str | None = field(default_factory=lambda: _env("MW_DB_HOST"))
    supabase_ref: str = field(default_factory=lambda: _env("MW_SUPABASE_REF", "evyczhxqcgahmkzpoank"))
    db_user: str = field(default_factory=lambda: _env("MW_DB_USER", "mw_engine"))

    llm_base_url: str = field(default_factory=lambda: _env(
        "MW_LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"))
    llm_api_key: str | None = field(default_factory=lambda: _env("MW_LLM_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("MW_LLM_MODEL", "gemini-flash-lite-latest"))
    llm_min_interval_s: float = field(default_factory=lambda: float(_env("MW_LLM_MIN_INTERVAL_S", "7")))

    alerts_email: str | None = field(default_factory=lambda: _env("MW_ALERTS_EMAIL"))
    alerts_password: str | None = field(default_factory=lambda: (_env("MW_ALERTS_PASSWORD") or "").replace(" ", "") or None)

    contact: str = field(default_factory=lambda: _env(
        "MW_CONTACT", "https://manuscript-watch-site.vercel.app/"))
    time_budget_min: float = field(default_factory=lambda: float(_env("MW_TIME_BUDGET_MIN", "45")))
    worker_name: str = field(default_factory=lambda: _env("GITHUB_RUN_ID", "local") + "-w" + _env("MW_WORKER_INDEX", "0"))
    worker_index: int = field(default_factory=lambda: int(_env("MW_WORKER_INDEX", "0") or 0))

    @property
    def user_agent(self) -> str:
        return f"ManuscriptWatch/1.0 (private collector research bot; +{self.contact})"
