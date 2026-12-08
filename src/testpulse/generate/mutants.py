"""Our own AST mutator (ARCHITECTURE §9), the kill runs and the mutant loop."""

from __future__ import annotations

import ast
import copy
import re
from collections.abc import Iterator

import structlog
from pydantic import BaseModel

from testpulse import ledger
from testpulse.generate.job import TargetJob
from testpulse.generate.writer import assemble_module, write_tests
from testpulse.llm.prompts import render
from testpulse.llm.router import LLMError
from testpulse.models import Mutant, Obligation, Target
from testpulse.plan.obligations import find_function

logger = structlog.get_logger(__name__)

_MUTANT_TIMEOUT_S = 60
_SURVIVORS_PER_ROUND = 5
_ROR = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
        ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}
_AOR = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.FloorDiv: ast.Mult,
        ast.Div: ast.Mult}
_ATOMS = (ast.Name, ast.Constant, ast.Attribute, ast.Call, ast.Subscript)
_LOG_CALL = re.compile(r"(^|\.)(print|log\w*)(\.|$)", re.IGNORECASE)


class EquivJudgeOut(BaseModel):
    equivalent: bool
    reason: str


# -- generation --------------------------------------------------------------

def _nodes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[tuple[int, ast.AST]]:
    """(line of the enclosing statement, node) for the body; annotations and f-strings aside."""
    stack: list[tuple[int, ast.AST]] = [(s.lineno, s) for s in reversed(function.body)]
    while stack:
        line, node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Assert
                      | ast.JoinedStr):
            continue
        if isinstance(node, ast.stmt):
            line = node.lineno
        yield line, node
        children: list[ast.AST] = []
        for name, value in ast.iter_fields(node):
            if name != "annotation":
                items = value if isinstance(value, list) else [value]
                children += [v for v in items if isinstance(v, ast.AST)]
        stack.extend((line, c) for c in reversed(children))


def _with(node: ast.AST, **changes: object) -> str:
    changed = copy.copy(node)
    for name, value in changes.items():
        setattr(changed, name, value)
    return ast.unparse(changed)


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str | bytes))


def _int_operands(operands: list[ast.expr]) -> Iterator[ast.Constant]:
    for operand in operands:
        if isinstance(operand, ast.UnaryOp) and isinstance(operand.op, ast.USub):
            operand = operand.operand
        if isinstance(operand, ast.Constant) and type(operand.value) is int:
            yield operand


def _changes(node: ast.AST) -> Iterator[tuple[str, ast.AST, str]]:
    """(operator, node to replace, replacement source)."""
    operands: list[ast.expr] = []
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        if len(node.ops) == 1 and type(node.ops[0]) in _ROR:
            yield "ROR", node, _with(node, ops=[_ROR[type(node.ops[0])]()])
    elif isinstance(node, ast.BinOp):
        operands = [node.left, node.right]
        if type(node.op) in _AOR and not any(map(_is_text, operands)):
            yield "AOR", node, _with(node, op=_AOR[type(node.op)]())
    elif isinstance(node, ast.AugAssign):
        operands = [node.value]
        if type(node.op) in _AOR and not _is_text(node.value):
            yield "AOR", node, _with(node, op=_AOR[type(node.op)]())
    elif isinstance(node, ast.BoolOp):
        swapped = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        yield "LOGIC", node, _with(node, op=swapped)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield "LOGIC", node, ast.unparse(node.operand)
    elif isinstance(node, ast.Return) and node.value is not None:
        if not (isinstance(node.value, ast.Constant) and node.value.value is None):
            yield "RETURN", node, "return None"
    elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
          and not _LOG_CALL.search(ast.unparse(node.value.func))):
        yield "CALLDROP", node, "pass"
    for constant in _int_operands(operands):
        yield "CONST", constant, repr(constant.value + 1)


def _line_starts(data: bytes) -> list[int]:
    starts = [0]
    for line in data.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def mutated_file(file_source: str, m: Mutant) -> str:
    """The file with exactly the node's span replaced."""
    data = file_source.encode("utf-8")
    starts = _line_starts(data)
    begin, end = starts[m.line - 1] + m.col, starts[m.end_line - 1] + m.end_col
    new = m.mutated
    try:  # a replaced expression keeps its own precedence
        if not isinstance(ast.parse(new, mode="eval").body, _ATOMS):
            new = f"({new})"
    except SyntaxError:
        pass  # a statement
    return (data[:begin] + new.encode("utf-8") + data[end:]).decode("utf-8")


def mutated_function(file_source: str, target: Target, m: Mutant) -> str:
    source = mutated_file(file_source, m)
    function = find_function(ast.parse(source), target)
    return "\n".join(source.splitlines()[function.lineno - 1 : function.end_lineno])


def _parses(source: str) -> bool:
    try:
        ast.parse(source)
    except SyntaxError:
        return False
    return True


def generate_mutants(file_source: str, target: Target, covered_lines: set[int],
                     boundary_lines: set[int], max_n: int) -> list[Mutant]:
    """Boundary mutants first (always), then the rest by line, capped."""
    found: list[tuple[bool, int, int, Mutant]] = []
    for statement_line, node in _nodes(find_function(ast.parse(file_source), target)):
        if statement_line not in covered_lines:
            continue
        for operator, old, new in _changes(node):
            mutant = Mutant(id="", line=old.lineno, col=old.col_offset, end_line=old.end_lineno,
                            end_col=old.end_col_offset, operator=operator,
                            original=ast.get_source_segment(file_source, old), mutated=new)
            if _parses(mutated_file(file_source, mutant)):
                boundary = operator == "ROR" and old.lineno in boundary_lines
                found.append((not boundary, old.lineno, old.col_offset, mutant))
    found.sort(key=lambda item: item[:3])
    limit = max(max_n, sum(1 for item in found if not item[0]))
    chosen = [item[3] for item in found[:limit]]
    for number, mutant in enumerate(chosen, start=1):
        mutant.id = f"M{number}"
    return chosen


# -- running -----------------------------------------------------------------

def statement_line(file_source: str, line: int) -> int:
    """First line of the innermost statement around `line` (coverage reports that one)."""
    return max((n.lineno for n in ast.walk(ast.parse(file_source))
                if isinstance(n, ast.stmt) and n.lineno <= line <= (n.end_lineno or n.lineno)),
               default=line)


def run_mutants(job: TargetJob, mutants: list[Mutant], only_tests: list[str] | None = None) -> None:
    """Each mutant against the kept tests that run its line (needs a current `job.coverage`)."""
    module = assemble_module(job.kept_tests())
    for m in mutants:
        line = statement_line(job.file_source, m.line)
        covering = [n for n in job.kept if line in job.coverage.lines_by_test.get(n, [])
                    and (only_tests is None or n in only_tests)]
        if not covering:
            if m.status is None:
                job.notes.append(f"mutant {m.id} (line {m.line}): not covered")
            continue
        job.check_deadline()
        job.runner.apply_mutant(job.target.file, mutated_file(job.file_source, m))
        try:
            result = job.runner.run_tests(
                {"test_mutant.py": module}, select=covering, timeout_s=_MUTANT_TIMEOUT_S,
                purpose="mutant", target=job.target.node_id)
        finally:
            job.runner.restore(job.target.file)
        killers = [o.name for o in result.outcomes if o.outcome in ("failed", "error")]
        if killers:
            m.status = "killed"
            m.killed_by = sorted({*m.killed_by, *killers})
        else:
            m.status = "survived"


def judge_survivors(job: TargetJob, mutants: list[Mutant]) -> None:
    function = find_function(ast.parse(job.file_source), job.target)
    original = "\n".join(job.file_source.splitlines()[function.lineno - 1 : function.end_lineno])
    for m in mutants:
        if m.status != "survived":
            continue
        messages = [
            {"role": "system", "content": render("equiv_judge")},
            {"role": "user", "content": f"ORIGINAL:\n{original}\n\nCHANGED:\n"
                                        f"{mutated_function(job.file_source, job.target, m)}"},
        ]
        try:
            verdict = job.router.complete_structured("equiv_judge", messages, EquivJudgeOut)
        except LLMError as exc:  # unsure means not equivalent
            job.notes.append(f"mutant {m.id}: equivalence not judged ({str(exc)[:100]})")
            continue
        if verdict.equivalent:
            m.status = "equivalent"
            job.notes.append(f"mutant {m.id}: equivalent - {verdict.reason[:200]}")


def _expression(segment: str) -> str:
    try:
        return ast.unparse(ast.parse(f"({segment})", mode="eval"))
    except SyntaxError:
        return segment


def boundary_mutants(job: TargetJob, obligation: Obligation) -> list[Mutant]:
    return [m for m in job.mutants if m.operator == "ROR" and m.line == obligation.line
            and obligation.detail == f"boundary {_expression(m.original)} (line {m.line})"]


def close_boundaries(job: TargetJob) -> None:
    for o in job.obligations.values():
        if o.kind != "boundary":
            continue
        mutants = boundary_mutants(job, o)
        killers = sorted({t for m in mutants for t in m.killed_by if t in job.kept})
        if killers:
            o.status, o.test_names, o.reason = "closed", killers, None
        elif mutants and all(m.status == "equivalent" for m in mutants):
            o.status, o.reason = "waived", "changing the comparison does not change behaviour"
        elif any(m.status == "survived" for m in mutants):
            o.status, o.reason = "open", "no kept test tells the two sides of the boundary apart"
        else:
            ran = statement_line(job.file_source, o.line) in job.coverage.executed_lines
            o.status = "open"
            o.reason = ("its mutant was never run" if ran
                        else "its line never ran in a kept test")


def mutation_score(mutants: list[Mutant]) -> float | None:
    killed = sum(m.status == "killed" for m in mutants)
    ran = killed + sum(m.status == "survived" for m in mutants)
    return round(killed / ran, 3) if ran else None


# -- loop --------------------------------------------------------------------

def _task_text(job: TargetJob, survivors: list[Mutant]) -> str:
    items = {m.id: o.id for o in job.obligations.values() if o.kind == "boundary"
             for m in boundary_mutants(job, o)}
    return "\n".join(
        f"line {m.line}: {m.original}  →  {m.mutated}"
        + (f"  (checklist item {items[m.id]})" if m.id in items else "")
        for m in survivors)


def mutant_loop(job: TargetJob) -> None:
    from testpulse.generate import protect  # protect imports this module

    boundary_lines = {o.line for o in job.obligations.values() if o.kind == "boundary"}
    job.mutants = generate_mutants(job.file_source, job.target,
                                   set(job.coverage.executed_lines), boundary_lines,
                                   job.profile.mutation_max)
    try:
        run_mutants(job, job.mutants)
        judge_survivors(job, job.mutants)
        close_boundaries(job)
        for _ in range(job.profile.mutation_rounds):
            job.check_deadline()
            survivors = [m for m in job.mutants if m.status == "survived"]
            survivors = survivors[:_SURVIVORS_PER_ROUND]
            if not survivors:
                break
            try:
                tests = write_tests(job, "mutant", _task_text(job, survivors))
            except LLMError as exc:
                job.notes.append(f"mutant round stopped: {str(exc)[:200]}")
                break
            new = protect.process_new_tests(job, tests, "mutant")
            if new:
                protect.measure(job)  # before the re-run: it needs the new tests' lines
                run_mutants(job, survivors, only_tests=new)
                protect.close_obligations(job)
                close_boundaries(job)
            if all(m.status == "survived" for m in survivors):
                break
    finally:
        ledger.record_mutants(job.router.run_id, job.target.node_id, job.mutants)
