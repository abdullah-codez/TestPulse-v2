"""Small functions over the ledger tables."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update

from testpulse.db import (
    ChangeVerdictRow,
    FindingRow,
    LLMCache,
    LLMCall,
    MutantRow,
    ObligationRow,
    Run,
    SandboxRun,
    SuiteTest,
    TargetRow,
    checkpoint,
    session_scope,
)


def new_run_id() -> str:
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def start_run(kind: str, repo_path: str, workspace_id: str, profile: str,
              run_id: str | None = None, status: str = "running") -> str:
    """A given `run_id` that already exists is reopened (a resumed run repeats its first step).
    The API registers a run as `queued` before it starts."""
    run_id = run_id or new_run_id()
    with session_scope() as s:
        s.merge(Run(run_id=run_id, kind=kind, repo_path=str(repo_path),
                    workspace_id=workspace_id, profile=profile, status=status))
    return run_id


def fail_runs_with_status(status: str, error: str) -> int:
    """Mark every run left in `status` as failed (its process is gone)."""
    with session_scope() as s:
        result = s.execute(update(Run).where(Run.status == status).values(
            status="failed", error=error, finished_at=datetime.now(UTC)))
        return result.rowcount or 0


def finish_run(run_id: str, status: str, cost_usd: float, report_path: str | None = None,
               error: str | None = None) -> None:
    with session_scope() as s:
        run = s.get_one(Run, run_id)
        run.status, run.cost_usd, run.report_path, run.error = status, cost_usd, report_path, error
        run.finished_at = datetime.now(UTC)
    checkpoint()  # the run's rows are now in the ledger file itself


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


def update_target(run_id: str, node_id: str, **fields: Any) -> None:
    """Fill in the row the plan created."""
    with session_scope() as s:
        s.execute(update(TargetRow).where(TargetRow.run_id == run_id,
                                          TargetRow.node_id == node_id).values(**fields))


def update_obligations(run_id: str, obligations: list[Any]) -> None:
    with session_scope() as s:
        for o in obligations:
            s.execute(update(ObligationRow).where(
                ObligationRow.run_id == run_id, ObligationRow.target == o.target,
                ObligationRow.obligation_id == o.id).values(status=o.status, reason=o.reason))


def record_mutants(run_id: str | None, target: str, mutants: list[Any]) -> None:
    with session_scope() as s:
        for m in mutants:
            s.add(MutantRow(run_id=run_id or "", target=target, mutant_id=m.id, line=m.line,
                            operator=m.operator, status=m.status))


def replace_suite_tests(workspace_id: str, node_id: str, *, ast_hash: str, rule_hash: str,
                        kinds: dict[str, str], file_path: str, run_id: str) -> None:
    with session_scope() as s:
        s.execute(update(SuiteTest).where(SuiteTest.workspace_id == workspace_id,
                                          SuiteTest.node_id == node_id).values(active=False))
        for name, kind in kinds.items():
            s.add(SuiteTest(workspace_id=workspace_id, node_id=node_id, ast_hash=ast_hash,
                            rule_hash=rule_hash, test_name=name, kind=kind, file_path=file_path,
                            created_run=run_id))


def set_suite_hash(workspace_id: str, node_id: str, ast_hash: str) -> None:
    with session_scope() as s:
        s.execute(update(SuiteTest).where(
            SuiteTest.workspace_id == workspace_id, SuiteTest.node_id == node_id,
            SuiteTest.active).values(ast_hash=ast_hash))


def save_findings(run_id: str, findings: list[Any]) -> None:
    """Replace the run's findings (a resumed run writes its report again)."""
    with session_scope() as s:
        s.execute(delete(FindingRow).where(FindingRow.run_id == run_id))
        for f in findings:
            s.add(FindingRow(run_id=run_id, finding_id=f.id, tier=f.tier, target=f.target,
                             json=f.model_dump_json()))


def findings_of(run_id: str) -> list[dict]:
    with session_scope() as s:
        rows = s.scalars(select(FindingRow).where(FindingRow.run_id == run_id)
                         .order_by(FindingRow.id))
        return [json.loads(row.json) for row in rows]


def save_verdicts(run_id: str, verdicts: list[Any]) -> None:
    with session_scope() as s:
        s.execute(delete(ChangeVerdictRow).where(ChangeVerdictRow.run_id == run_id))
        for v in verdicts:
            s.add(ChangeVerdictRow(run_id=run_id, target=v.target, test_name=v.test_name,
                                   verdict=v.verdict, json=v.model_dump_json()))


def _row(row: Any) -> dict:
    values = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in values.items()}


def recent_runs(limit: int = 50) -> list[dict]:
    with session_scope() as s:
        rows = s.scalars(select(Run).order_by(Run.started_at.desc()).limit(limit))
        return [_row(r) for r in rows]


def run_with_targets(run_id: str) -> dict | None:
    with session_scope() as s:
        run = s.get(Run, run_id)
        if run is None:
            return None
        targets = s.scalars(select(TargetRow).where(TargetRow.run_id == run_id)
                            .order_by(TargetRow.id))
        return {**_row(run), "targets": [_row(t) for t in targets]}


def active_suite_tests(workspace_id: str, node_id: str | None = None) -> list[dict]:
    query = select(SuiteTest).where(SuiteTest.workspace_id == workspace_id, SuiteTest.active)
    if node_id:
        query = query.where(SuiteTest.node_id == node_id)
    with session_scope() as s:
        return [_row(r) for r in s.scalars(query.order_by(SuiteTest.node_id, SuiteTest.id))]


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
