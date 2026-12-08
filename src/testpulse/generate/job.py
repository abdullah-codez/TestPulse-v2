"""Everything one target worker knows about its target."""

from __future__ import annotations

import ast
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from testpulse.config import Profile, Settings
from testpulse.kb.knowledge_base import KnowledgeBase
from testpulse.llm.router import BudgetExceeded, LLMRouter
from testpulse.models import (
    Candidate,
    CoverageData,
    GeneratedTest,
    Mutant,
    Obligation,
    RuleCard,
    Target,
)
from testpulse.plan.obligations import find_function
from testpulse.sandbox.runner import SandboxRunner

STRUCTURAL = ("branch", "boundary", "raise")


@dataclass
class TargetJob:
    target: Target
    obligations: dict[str, Obligation]  # id -> obligation
    cards: list[RuleCard]  # direct cards for this target
    profile: Profile
    settings: Settings
    router: LLMRouter
    runner: SandboxRunner
    kb: KnowledgeBase
    snapshot_dir: Path
    work_dir: Path  # runs/<run_id>/work/<target_slug>/
    file_source: str  # target file source (from snapshot)
    tp_setup: str = ""  # the repo's setup file, summarised for the Writer
    tests: dict[str, GeneratedTest] = field(default_factory=dict)  # every test ever accepted
    kept: list[str] = field(default_factory=list)  # names of currently kept tests
    coverage: CoverageData | None = None  # from the last coverage run of the kept suite
    measured: list[str] | None = None  # the tests that run covered
    mutants: list[Mutant] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)  # failing pinned tests
    notes: list[str] = field(default_factory=list)  # human-readable log lines
    deadline_ts: float = 0.0
    saved_files: int = 0

    def check_deadline(self) -> None:
        if self.deadline_ts and time.time() > self.deadline_ts:
            raise BudgetExceeded("time")

    def kept_tests(self) -> list[GeneratedTest]:
        return [self.tests[name] for name in self.kept]

    def save_work(self, label: str, source: str) -> None:
        """Keep each generated module for debugging."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.saved_files += 1
        safe = re.sub(r"[^A-Za-z0-9]+", "_", label)
        (self.work_dir / f"{self.saved_files:02d}_{safe}.py").write_text(source, encoding="utf-8")


def target_slug(node_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", node_id)  # "::" becomes "__"


def executable_lines(file_source: str, start: int, end: int) -> set[int]:
    """First line of every statement of the function at `start`, nested function bodies aside."""
    tree = ast.parse(file_source)
    function = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.lineno == start)
    lines: set[int] = set()
    stack: list[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.stmt):
            docstring = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            if not docstring and not isinstance(node, ast.Global | ast.Nonlocal):
                lines.add(node.lineno)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.expr):
            stack.extend(ast.iter_child_nodes(node))
    return {line for line in lines if line <= end}


def function_node(job: TargetJob) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return find_function(ast.parse(job.file_source), job.target)


def target_lines(job: TargetJob) -> set[int]:
    return executable_lines(job.file_source, job.target.start_line, job.target.end_line)
