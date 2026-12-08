from __future__ import annotations

import ast
from pathlib import Path

import pytest

from testpulse.config import settings
from testpulse.generate.job import TargetJob
from testpulse.generate.mutants import (
    generate_mutants,
    mutated_file,
    mutated_function,
    mutation_score,
    run_mutants,
    statement_line,
)
from testpulse.generate.protect import measure
from testpulse.generate.writer import parse_module
from testpulse.models import Target
from testpulse.prepare.setup_file import support_files
from testpulse.sandbox.runner import LocalSandbox

SOURCE = """LIMIT = 10


def over(x, items):
    total = x + 1
    items.append(total)
    if not (x == 0 or total > LIMIT):
        return "no"
    return "big"
"""


def _target(source: str = SOURCE) -> Target:
    return Target(node_id="calc.py::over", scope="unit", score=1, ast_hash="h", file="calc.py",
                  start_line=4, end_line=len(source.splitlines()))


def test_boundary_mutants_come_first_and_survive_a_zero_cap() -> None:
    covered = {5, 6, 7, 8, 9}
    only = generate_mutants(SOURCE, _target(), covered, {7}, 0)
    assert [(m.operator, m.line, m.original) for m in only] == [
        ("ROR", 7, "x == 0"), ("ROR", 7, "total > LIMIT")]
    every = generate_mutants(SOURCE, _target(), covered, {7}, 50)
    assert [m.id for m in every][:2] == ["M1", "M2"] and every[0].operator == "ROR"
    assert [m.line for m in every[2:]] == sorted(m.line for m in every[2:])
    assert {m.operator for m in every} == {"ROR", "AOR", "CONST", "LOGIC", "RETURN", "CALLDROP"}
    assert len(generate_mutants(SOURCE, _target(), covered, {7}, 4)) == 4
    assert all(m.line != 8 for m in generate_mutants(SOURCE, _target(), {5, 7}, set(), 50))


def test_only_the_nodes_span_changes() -> None:
    mutants = generate_mutants(SOURCE, _target(), {5, 6, 7, 8, 9}, set(), 50)
    for m in mutants:
        changed = mutated_file(SOURCE, m)
        ast.parse(changed)
        before, after = SOURCE.splitlines(), changed.splitlines()
        assert [i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b] == [
            m.line - 1], m
    by_original = {(m.operator, m.original): m for m in mutants}
    negation = by_original["LOGIC", "not (x == 0 or total > LIMIT)"]
    assert "if (x == 0 or total > LIMIT):" in mutated_file(SOURCE, negation)
    assert mutated_function(SOURCE, _target(), by_original["CALLDROP", "items.append(total)"]
                            ).splitlines()[2] == "    pass"
    assert statement_line("def f(a):\n    return (a >\n            1)\n", 3) == 2


@pytest.fixture
def job(tmp_path: Path):
    source = "def over(x):\n    return x > 10\n"
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "calc.py").write_text(source, encoding="utf-8")
    runner = LocalSandbox()
    runner.start(tmp_path / "app", support_files("VALUE = 1\n"))
    target = Target(node_id="calc.py::over", scope="unit", score=1, ast_hash="h", file="calc.py",
                    start_line=1, end_line=2)
    job = TargetJob(target=target, obligations={}, cards=[], profile=settings.profile("standard"),
                    settings=settings, router=None, runner=runner, kb=None,
                    snapshot_dir=tmp_path / "app", work_dir=tmp_path / "work", file_source=source)
    yield job
    runner.stop()


def test_kill_matrix_and_restore(job: TargetJob) -> None:
    _, tests = parse_module(
        "from calc import over\n\n\ndef test_far():\n    assert over(100) is True\n\n\n"
        "def test_at_limit():\n    assert over(10) is False\n", job.target.node_id)
    job.tests = {t.name: t for t in tests}
    job.kept = ["test_far", "test_at_limit"]
    measure(job)
    mutants = generate_mutants(job.file_source, job.target, {2}, {2}, 10)
    ror = mutants[0]
    run_mutants(job, [ror], only_tests=["test_far"])
    assert ror.status == "survived" and mutation_score([ror]) == 0.0
    run_mutants(job, mutants)
    assert ror.status == "killed" and ror.killed_by == ["test_at_limit"]
    assert (job.runner.work / "app" / "calc.py").read_text(encoding="utf-8") == job.file_source
    with pytest.raises(ValueError):
        job.runner.apply_mutant("../outside.py", "")
