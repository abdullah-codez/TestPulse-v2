"""Settings and loop profiles (CONTRACTS §6). Values come from the environment or `.env`."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROLES = ("setup_writer", "rule_reader", "writer", "oracle", "equiv_judge", "triage_judge",
         "change_reader")


@dataclass(frozen=True)
class Profile:
    name: str
    fix_setup_rounds: int
    stability_runs: int
    coverage_rounds: int
    mutation_max: int
    mutation_rounds: int
    oracle_samples_on_failure: int


PROFILES = {
    "quick": Profile("quick", 1, 1, 1, 0, 0, 1),
    "standard": Profile("standard", 2, 2, 2, 10, 1, 3),
    "thorough": Profile("thorough", 2, 3, 3, 15, 2, 3),
}


def _memory_bytes(limit: str) -> int:
    """Docker-style size ("2048m", "2g") in bytes."""
    units = {"k": 1024, "m": 1024**2, "g": 1024**3}
    text = limit.strip().lower().removesuffix("b")
    return int(float(text[:-1]) * units[text[-1]]) if text[-1] in units else int(text)


def _env(name: str, default):
    return Field(default=default, alias=name)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8", case_sensitive=False, extra="ignore", populate_by_name=True
    )

    # Keys and embeddings
    deepseek_api_key: str = _env("DEEPSEEK_API_KEY", "")
    embedding_api_key: str = _env("TESTPULSE_EMBEDDING_API_KEY", "")
    embedding_model: str = _env("TESTPULSE_EMBEDDING_MODEL", "jina_ai/jina-embeddings-v5-omni-small")
    embedding_batch_size: int = _env("TESTPULSE_EMBEDDING_BATCH_SIZE", 32)
    embedding_document_task: str = _env("TESTPULSE_EMBEDDING_DOCUMENT_TASK", "retrieval.passage")
    embedding_query_task: str = _env("TESTPULSE_EMBEDDING_QUERY_TASK", "retrieval.query")
    embedding_dimensions: int | None = _env("TESTPULSE_EMBEDDING_DIMENSIONS", None)

    # Models per role (comma-separated litellm slugs)
    models_setup_writer: str = _env("TESTPULSE_MODELS_SETUP_WRITER", "")
    models_rule_reader: str = _env("TESTPULSE_MODELS_RULE_READER", "")
    models_writer: str = _env("TESTPULSE_MODELS_WRITER", "")
    models_oracle: str = _env("TESTPULSE_MODELS_ORACLE", "")
    models_equiv_judge: str = _env("TESTPULSE_MODELS_EQUIV_JUDGE", "")
    models_triage_judge: str = _env("TESTPULSE_MODELS_TRIAGE_JUDGE", "")
    models_change_reader: str = _env("TESTPULSE_MODELS_CHANGE_READER", "")

    llm_timeout_seconds: int = _env("TESTPULSE_LLM_TIMEOUT_SECONDS", 180)
    llm_max_retries: int = _env("TESTPULSE_LLM_MAX_RETRIES", 3)
    llm_cache: bool = _env("TESTPULSE_LLM_CACHE", True)
    llm_backoff_base_seconds: float = _env("TESTPULSE_LLM_BACKOFF_BASE_SECONDS", 1.0)

    # Run shape
    workspace_dir: Path = _env("TESTPULSE_WORKSPACE_DIR", Path(".testpulse"))
    default_profile: str = _env("TESTPULSE_PROFILE", "standard")
    max_targets: int = _env("TESTPULSE_MAX_TARGETS", 10)
    workers: int = _env("TESTPULSE_WORKERS", 4)
    run_budget_usd: float = _env("TESTPULSE_RUN_BUDGET_USD", 1.00)
    run_time_limit_seconds: int = _env("TESTPULSE_RUN_TIME_LIMIT_SECONDS", 1800)

    # Sandbox
    sandbox_backend: str = _env("TESTPULSE_SANDBOX_BACKEND", "docker")
    sandbox_image: str = _env("TESTPULSE_SANDBOX_IMAGE", "testpulse/sandbox:latest")
    sandbox_memory_limit: str = _env("TESTPULSE_SANDBOX_MEMORY_LIMIT", "2048m")
    sandbox_cpus: str = _env("TESTPULSE_SANDBOX_CPUS", "2.0")
    sandbox_timeout_seconds: int = _env("TESTPULSE_SANDBOX_TIMEOUT_SECONDS", 120)

    # API
    api_host: str = _env("TESTPULSE_API_HOST", "127.0.0.1")
    api_port: int = _env("TESTPULSE_API_PORT", 8000)
    log_level: str = _env("TESTPULSE_LOG_LEVEL", "INFO")

    # Knowledge base retrieval and Writer tools (ported from v1)
    rag_max_dependency_chunks: int = _env("TESTPULSE_RAG_MAX_DEPENDENCY_CHUNKS", 12)
    rag_docs_top_k: int = _env("TESTPULSE_RAG_DOCS_TOP_K", 3)
    rag_docs_callee_queries: int = _env("TESTPULSE_RAG_DOCS_CALLEE_QUERIES", 6)
    rag_docs_max: int = _env("TESTPULSE_RAG_DOCS_MAX", 7)
    rag_doc_chunk_chars: int = _env("TESTPULSE_RAG_DOC_CHUNK_CHARS", 2000)
    planner_tool_result_chars: int = _env("TESTPULSE_PLANNER_TOOL_RESULT_CHARS", 4000)
    planner_tool_total_chars: int = _env("TESTPULSE_PLANNER_TOOL_TOTAL_CHARS", 24000)

    @field_validator("embedding_dimensions", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if v == "" else v

    @property
    def kb_dir(self) -> Path:
        return self.workspace_dir / "kb"

    @property
    def qdrant_path(self) -> Path:
        return self.workspace_dir / "qdrant"

    def models_for(self, role: str) -> list[str]:
        if role not in ROLES:
            raise ValueError(f"unknown role: {role!r}")
        models = [m.strip() for m in getattr(self, f"models_{role}").split(",") if m.strip()]
        if not models:
            raise ValueError(
                f"No model configured for role '{role}': set TESTPULSE_MODELS_{role.upper()} in .env"
            )
        return models

    def profile(self, name: str | None = None) -> Profile:
        chosen = name or self.default_profile
        if chosen not in PROFILES:
            raise ValueError(f"unknown profile {chosen!r}; choose one of {sorted(PROFILES)}")
        return PROFILES[chosen]

    def effective_workers(self) -> int:
        limits = [self.workers, (os.cpu_count() or 2) - 1]
        try:
            import psutil

            limits.append(
                psutil.virtual_memory().available // _memory_bytes(self.sandbox_memory_limit)
            )
        except ImportError:
            pass
        return max(1, int(min(limits)))


def home_dir() -> Path:
    """Where `.env` and a relative workspace live: TESTPULSE_HOME, else the TestPulse checkout
    (an editable install), else the current directory. An MCP client starts the server inside
    the repository under test, whose `.env` is not ours and which we never write to."""
    if os.environ.get("TESTPULSE_HOME"):
        return Path(os.environ["TESTPULSE_HOME"]).resolve()
    checkout = Path(__file__).resolve().parents[2]
    return checkout if (checkout / "pyproject.toml").is_file() else Path.cwd()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # TESTPULSE_ENV_FILE="" turns the .env file off (the test suite does this).
    env_file = os.environ.get("TESTPULSE_ENV_FILE", str(home_dir() / ".env"))
    settings = Settings(_env_file=env_file or None)
    settings.workspace_dir = (home_dir() / settings.workspace_dir).resolve()
    return settings


# The ported v1 modules import this object directly.
settings = get_settings()
