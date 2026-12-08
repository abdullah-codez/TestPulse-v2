"""Small functions over the ledger tables."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from testpulse.db import LLMCache, LLMCall, ObligationRow, Run, SandboxRun, TargetRow, session_scope


def new_run_id() -> str:
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def start_run(kind: str, repo_path: str, workspace_id: str, profile: str,
              run_id: str | None = None) -> str:
    """A given `run_id` that already exists is reopened (a resumed run repeats its first step)."""
    run_id = run_id or new_run_id()
    with session_scope() as s:
        s.merge(Run(run_id=run_id, kind=kind, repo_path=str(repo_path),
                    workspace_id=workspace_id, profile=profile, status="running"))
    return run_id


def finish_run(run_id: str, status: str, cost_usd: float, report_path: str | None = None,
               error: str | None = None) -> None:
    with session_scope() as s:
        run = s.get_one(Run, run_id)
        run.status, run.cost_usd, run.report_path, run.error = status, cost_usd, report_path, error
        run.finished_at = datetime.now(UTC)


def log_llm_call(**fields: Any) -> None:
    with session_scope() as s:
        s.add(LLMCall(**fields))


def cache_get(key: str) -> str | None:
    with session_scope() as s:
        row = s.get(LLMCache, key)
        return row.response_text if row else None


def cache_put(key: str, model: str, text: str) -> None:
    with session_scope() as s:
        s.merge(LLMCache(cache_key=key, model=model, response_text=text))


def log_sandbox_run(**fields: Any) -> None:
    with session_scope() as s:
        s.add(SandboxRun(**fields))


def record_target(**fields: Any) -> None:
    with session_scope() as s:
        s.add(TargetRow(**fields))


def record_obligations(run_id: str, obligations: list[Any]) -> None:
    with session_scope() as s:
        for o in obligations:
            s.add(ObligationRow(run_id=run_id, target=o.target, obligation_id=o.id, kind=o.kind,
                                status=o.status, reason=o.reason))


def llm_call_counts(run_id: str) -> tuple[int, int]:
    """(calls sent to a provider, cache hits) for one run."""
    with session_scope() as s:
        rows = s.execute(
            select(LLMCall.cache_hit, func.count()).where(LLMCall.run_id == run_id)
            .group_by(LLMCall.cache_hit)
        ).all()
    counts = {bool(hit): n for hit, n in rows}
    return counts.get(False, 0), counts.get(True, 0)


def run_cost(run_id: str) -> float:
    with session_scope() as s:
        total = s.scalar(select(func.sum(LLMCall.cost_usd)).where(LLMCall.run_id == run_id))
    return float(total or 0.0)
