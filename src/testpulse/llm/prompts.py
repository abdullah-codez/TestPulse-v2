"""Prompt files live in src/testpulse/prompts/<name>.md; literal braces are written {{ }}."""

from __future__ import annotations

from pathlib import Path

_DIR = Path(__file__).resolve().parents[1] / "prompts"


def load_prompt(name: str) -> str:
    return (_DIR / f"{name}.md").read_text(encoding="utf-8")


def render(name: str, **fields: object) -> str:
    return load_prompt(name).format_map(fields)
