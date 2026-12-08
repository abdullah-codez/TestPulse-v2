"""What the CLI (and, in M5, MCP and FastAPI) call."""

from __future__ import annotations

import time

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.workflow.snapshot_graph import run_snapshot, summaries


def verify_snapshot(repo_path: str, targets: list[str] | None = None, profile: str | None = None,
                    *, settings: Settings | None = None) -> dict:
    """Check the code as it is now: protect tests for every planned target."""
    settings = settings or get_settings()
    started = time.monotonic()
    state = run_snapshot(repo_path, settings, targets, profile)
    return {
        "run_id": state["run_id"],
        "targets": summaries(state),
        "cost_usd": ledger.run_cost(state["run_id"]),
        "seconds": round(time.monotonic() - started, 1),
        "report_path": state.get("report_path"),
        "errors": state.get("errors") or [],
    }
