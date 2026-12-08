"""Hermetic settings: tests never read the developer's .env and never touch the network."""

from __future__ import annotations

import os

os.environ["TESTPULSE_ENV_FILE"] = ""
for _name in list(os.environ):
    if _name.startswith("TESTPULSE_") and _name != "TESTPULSE_ENV_FILE":
        del os.environ[_name]
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("JINA_API_KEY", None)

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from testpulse.config import ROLES, settings  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "workspace")
    monkeypatch.setattr(settings, "llm_backoff_base_seconds", 0.0)
    monkeypatch.setattr(settings, "sandbox_backend", "local")
    for role in ROLES:
        monkeypatch.setattr(settings, f"models_{role}", "fake/primary")
