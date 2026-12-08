"""Graph state (CONTRACTS §4). Values stay JSON-friendly; Pydantic objects are stored as dumps."""

from __future__ import annotations

import operator
from typing import Annotated, NotRequired, TypedDict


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
    findings: list[dict]  # Finding dumps
    run_env: dict[str, str]  # variables needed to run a finding's test by hand
    report_path: str
    notes: Annotated[list[str], operator.add]  # for the report's Notes section
    errors: Annotated[list[str], operator.add]


class ChangeState(TypedDict, total=False):
    run_id: str
    repo_path: str
    workspace_id: str  # the repository's: suites, setup file and rule book are kept under it
    profile: str
    started_ts: float
    base_ref: str
    head_ref: str
    task_statement: str
    base_dir: str
    head_dir: str
    snapshot_dir: str  # = head_dir, what triage and the report work on
    setup_dir: str  # head's setup file (and the report's)
    base_setup_dir: str  # base's own setup file, or head's when base's could not be made
    changed_nodes: list[str]
    affected_nodes: list[str]  # direct callers of a changed function
    diffs: dict[str, str]  # file -> unified diff
    targets: list[dict]  # head Target dumps of changed and affected nodes
    obligations: dict[str, list[dict]]
    baseline_results: Annotated[list[dict], operator.add]
    behaviour_changes: list[dict]
    unaccepted: list[dict]  # saved tests that already fail on base: a difference not yet accepted
    carry: dict[str, list[dict]]  # node_id -> rule tests of its old suite that pass on head
    verdicts: list[dict]
    suite_updates: Annotated[list[dict], operator.add]
    target_results: Annotated[list[dict], operator.add]
    findings: list[dict]
    run_env: dict[str, str]
    report_path: str
    notes: Annotated[list[str], operator.add]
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
    mode: NotRequired[str]  # full (default) | baseline | hunt
    kb_id: NotRequired[str]  # knowledge base to use when it is not the repository's own
    pool: NotRequired[str]  # sandbox pool name when a run has more than one app copy
    carry: NotRequired[list[dict]]  # rule tests to keep in the new suite, unchanged
