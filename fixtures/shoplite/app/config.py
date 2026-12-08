"""Application settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: os.environ.get("DATABASE_URL", "sqlite:///./shoplite.db")
    )
    secret_key: str = field(
        default_factory=lambda: os.environ.get("SHOPLITE_SECRET_KEY", "dev-only-secret-key")
    )
    token_ttl_seconds: int = field(default_factory=lambda: _env_int("SHOPLITE_TOKEN_TTL", 3600))
    password_iterations: int = field(
        default_factory=lambda: _env_int("SHOPLITE_PASSWORD_ITERATIONS", 50_000)
    )


settings = Settings()
