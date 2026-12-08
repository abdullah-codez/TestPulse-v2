"""Shared Pydantic models (CONTRACTS §3)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Scope = Literal["unit", "integration"]


class RuleExample(BaseModel):
    input: str
    output: str


class RuleLink(BaseModel):
    node_id: str
    confidence: float = Field(ge=0, le=1)


class RuleCard(BaseModel):
    rule_id: str
    quote: str
    statement: str
    examples: list[RuleExample] = []
    layer: Literal["service", "api", "db"]
    links: list[RuleLink] = []
    doc_location: str
    section_hash: str


class Target(BaseModel):
    node_id: str
    scope: Scope
    score: float
    ast_hash: str
    file: str
    start_line: int
    end_line: int
    route: str | None = None
    rule_ids: list[str] = []


ObligationKind = Literal["branch", "boundary", "raise", "rule"]
ObligationStatus = Literal["open", "closed", "infeasible", "waived", "finding"]


class Obligation(BaseModel):
    id: str
    target: str
    kind: ObligationKind
    line: int | None = None
    side: Literal["true", "false"] | None = None
    exception: str | None = None
    rule_id: str | None = None
    example_index: int | None = None
    detail: str
    status: ObligationStatus = "open"
    reason: str | None = None
    test_names: list[str] = []


class GeneratedTest(BaseModel):
    name: str
    target: str
    kind: Literal["protect", "bug_hunt"]
    obligations: list[str] = []
    source: str
    imports: list[str] = []
    observed: list[str] = []
    pinned: bool = False
    expected_repr: str | None = None
    derivation: str | None = None
    from_example: bool = False
    rule_id: str | None = None


class ExecOutcome(BaseModel):
    """One test in one run."""

    name: str
    outcome: Literal["passed", "failed", "error", "skipped"]
    # assertion | did_not_raise | exception_in_target | exception_in_test | setup_error |
    # collection_error | timeout
    failure_kind: str | None = None
    message: str = ""
    location: str | None = None


class CoverageData(BaseModel):
    lines_by_test: dict[str, list[int]]
    executed_lines: list[int]
    executed_arcs: list[tuple[int, int]]


class RunResult(BaseModel):
    outcomes: list[ExecOutcome]
    coverage: CoverageData | None = None
    observed: dict[str, list[str]] = {}
    observed_errors: dict[str, str] = {}
    duration_s: float
    exit_code: int
    log_tail: str = ""


class Mutant(BaseModel):
    id: str
    line: int
    col: int
    end_line: int
    end_col: int
    operator: str
    original: str
    mutated: str
    status: Literal["killed", "survived", "equivalent", "error"] | None = None
    killed_by: list[str] = []


class TargetResult(BaseModel):
    node_id: str
    status: Literal["done", "budget_exhausted", "error"]
    obligations: list[Obligation]
    kept_tests: list[str]
    line_coverage: float
    mutation_score: float | None
    candidates: list[Candidate] = []
    notes: list[str] = []  # the worker's log lines; crash notes reach the report
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str | None = None


class Candidate(BaseModel):
    id: str
    target: str
    test: GeneratedTest
    rule: RuleCard
    failure: ExecOutcome
    observed_repr: str
    expected_repr: str
    oracle_samples: list[str] = []


TargetResult.model_rebuild()

Tier = Literal["confirmed", "high", "medium", "needs_decision"]


class Finding(BaseModel):
    id: str
    tier: Tier
    target: str
    file: str
    line: int | None
    rule_id: str
    rule_quote: str
    doc_location: str
    expected: str
    observed: str
    derivation: str
    strength: Literal["example", "consistent", "single", "split"]
    flags: list[str]
    judge_score: float | None
    judge_reason: str
    test_code: str
    run_command: str
    log_tail: str


class ChangeVerdict(BaseModel):
    target: str
    test_name: str
    old_value: str
    new_value: str
    verdict: Literal["intended", "regression", "unclear"]
    reason: str


class KnowledgeBaseSummary(BaseModel):
    """Outcome of building the knowledge base (graph + code RAG + document RAG)."""

    workspace_path: str
    workspace_id: str
    kb_dir: str
    files: int = 0
    symbols: int = 0
    edges: int = 0
    entry_points: int = 0
    code_chunks: int = 0
    doc_chunks: int = 0
    external_docs: int = 0
    indexed: bool = False
    code_collection: str
    docs_collection: str
    graph_path: str
    hashes_path: str
    report_path: str
    built_at: datetime
    extra: dict[str, Any] = {}
