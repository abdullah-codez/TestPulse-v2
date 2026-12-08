"""Graph state (CONTRACTS §4). Values stay JSON-friendly; Pydantic objects are stored as dumps."""

from __future__ import annotations

import operator
from typing import Annotated, TypedDict


class SnapshotState(TypedDict, total=False):
    run_id: str
    repo_path: str
    workspace_id: str
    snapshot_dir: str
    profile: str  # quick | standard | thorough
    requested_targets: list[str] | None  # explicit node ids, or None = rank
    setup_dir: str  # dir holding tp_setup.py
    started_ts: float  # run start, for the time limit
    rule_count: int
    targets: list[dict]  # Target dumps
    obligations: dict[str, list[dict]]  # node_id -> Obligation dumps
    target_results: Annotated[list[dict], operator.add]  # TargetResult dumps
    findings: list[dict]  # Finding dumps (M5)
    report_path: str
    errors: Annotated[list[str], operator.add]


class TargetTask(TypedDict):  # payload sent with Send("target_worker", ...)
    run_id: str
    repo_path: str
    workspace_id: str
    snapshot_dir: str
    profile: str
    setup_dir: str
    target: dict
    obligations: list[dict]
    budget_usd: float
    deadline_ts: float
