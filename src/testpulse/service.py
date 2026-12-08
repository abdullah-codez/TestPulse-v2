"""The one place the CLI, FastAPI and MCP call."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.generate.suite_store import suite_index
from testpulse.kb.knowledge_base import compute_workspace_id
from testpulse.workflow.change_graph import run_change
from testpulse.workflow.snapshot_graph import run_snapshot, summaries
from testpulse.workspace_lock import workspace_lock

# One run at a time per process: runs share the workspace's knowledge base and vector store,
# which cannot be written by two runs at once. `workspace_lock` does the same across processes.
_RUN_LOCK = threading.Lock()


def _result(state: dict, started: float) -> dict:
    return {
        "run_id": state["run_id"],
        "findings": state.get("findings") or [],
        "targets": summaries(state),
        "cost_usd": ledger.run_cost(state["run_id"]),
        "seconds": round(time.monotonic() - started, 1),
        "report_path": state.get("report_path"),
        "errors": state.get("errors") or [],
    }


def verify_snapshot(repo_path: str, targets: list[str] | None = None, profile: str | None = None,
                    *, run_id: str | None = None, settings: Settings | None = None) -> dict:
    """Check the code as it is now: protect tests and rule checks for every planned target."""
    settings = settings or get_settings()
    with _RUN_LOCK, workspace_lock("snapshot run", settings):
        started = time.monotonic()
        state = run_snapshot(repo_path, settings, targets, profile, run_id=run_id)
        return _result(state, started)


def verify_change(repo_path: str, base_ref: str, head_ref: str, task_statement: str,
                  profile: str | None = None, *, run_id: str | None = None,
                  settings: Settings | None = None) -> dict:
    """Check a change: which saved behaviour changed, whether the task asked for it, and
    whether the changed functions still follow the documented rules."""
    settings = settings or get_settings()
    with _RUN_LOCK, workspace_lock("change run", settings):
        started = time.monotonic()
        state = run_change(repo_path, settings, base_ref, head_ref, task_statement, profile,
                           run_id=run_id)
        return {**_result(state, started), "verdicts": state.get("verdicts") or [],
                "suite_updates": state.get("suite_updates") or [],
                "unaccepted": state.get("unaccepted") or []}


def register_run(kind: str, repo_path: str, profile: str | None = None,
                 settings: Settings | None = None) -> str:
    """Check the request and put the run in the ledger as `queued` before it starts, so its id
    can be given out at once."""
    settings = settings or get_settings()
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"repository not found: {repo}")
    return ledger.start_run(kind, str(repo), compute_workspace_id(repo),
                            settings.profile(profile).name, status="queued")


def fail_run(run_id: str, error: str) -> None:
    ledger.finish_run(run_id, "failed", ledger.run_cost(run_id), error=error[:2000])


def get_findings(run_id: str) -> list[dict]:
    if ledger.run_with_targets(run_id) is None:
        raise KeyError(f"unknown run: {run_id}")
    return ledger.findings_of(run_id)


def list_runs(limit: int = 50) -> list[dict]:
    return ledger.recent_runs(limit)


def get_run(run_id: str) -> dict:
    run = ledger.run_with_targets(run_id)
    if run is None:
        raise KeyError(f"unknown run: {run_id}")
    return run


def suite_of_workspace(workspace_id: str, target: str | None = None,
                       settings: Settings | None = None) -> list[dict]:
    """The saved tests, with the hashes of the code and rules they were written for."""
    entries = suite_index(workspace_id, settings or get_settings()).values()
    rows = ledger.active_suite_tests(workspace_id, target)
    runs = {e["node_id"]: e["run_id"] for e in entries}
    return [{"target": r["node_id"], "test_name": r["test_name"], "kind": r["kind"],
             "ast_hash": r["ast_hash"], "rule_hash": r["rule_hash"], "file_path": r["file_path"],
             "run_id": runs.get(r["node_id"], r["created_run"])} for r in rows]


def get_suite(repo_path: str, target: str | None = None) -> list[dict]:
    return suite_of_workspace(compute_workspace_id(Path(repo_path)), target)
