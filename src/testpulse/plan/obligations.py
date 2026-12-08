"""The checklist of one target: branches, boundaries and raises from its AST, plus its rules."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

from testpulse.models import Obligation, RuleCard, Target
from testpulse.prepare.rulebook import cards_for

_BOUNDARY_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)


def _find_function(tree: ast.Module, target: Target) -> ast.FunctionDef | ast.AsyncFunctionDef:
    name = target.node_id.split("::")[-1].split("@")[0]
    for node in ast.walk(tree):
        if (isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                and node.name == name and node.lineno == target.start_line):
            return node
    raise ValueError(f"{target.node_id}: no function '{name}' at {target.file}:{target.start_line}")


def _walk(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.AST]:
    """Every node of the body in source order, leaving out nested functions and asserts."""
    stack: list[ast.AST] = list(reversed(function.body))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Assert):
            continue
        yield node
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _is_bound(node: ast.expr) -> bool:
    """A numeric literal or an UPPER_CASE name."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float) and not isinstance(node.value, bool)
    return isinstance(node, ast.Name) and node.id.isupper()


def _status_code(call: ast.Call) -> int | None:
    value = next((k.value for k in call.keywords if k.arg == "status_code"),
                 call.args[0] if call.args else None)
    if isinstance(value, ast.Constant) and isinstance(value.value, int):
        return value.value
    if isinstance(value, ast.Attribute | ast.Name):  # status.HTTP_404_NOT_FOUND
        match = re.search(r"HTTP_(\d{3})", ast.unparse(value))
        return int(match.group(1)) if match else None
    return None


def _exception_name(exc: ast.expr | None) -> str | None:
    if isinstance(exc, ast.Name):
        return exc.id
    if not isinstance(exc, ast.Call):
        return None  # bare re-raise, or something we cannot name
    name = ast.unparse(exc.func)
    if name.split(".")[-1] == "HTTPException":
        code = _status_code(exc)
        return f"HTTPException:{code}" if code else "HTTPException"
    return name


def _structural(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[dict]:
    found: list[dict] = []
    for node in _walk(function):
        if isinstance(node, ast.If | ast.While):
            keyword = "while" if isinstance(node, ast.While) else "if"
            test = ast.unparse(node.test)
            for side in ("true", "false"):
                found.append({"kind": "branch", "line": node.lineno, "side": side,
                              "detail": f"{keyword} {test} (line {node.lineno}): {side} side"})
        elif isinstance(node, ast.Compare) and len(node.ops) == 1:
            if (isinstance(node.ops[0], _BOUNDARY_OPS)
                    and (_is_bound(node.left) or _is_bound(node.comparators[0]))):
                found.append({"kind": "boundary", "line": node.lineno,
                              "detail": f"boundary {ast.unparse(node)} (line {node.lineno})"})
        elif isinstance(node, ast.Raise):
            name = _exception_name(node.exc)
            if name:
                found.append({"kind": "raise", "line": node.lineno, "exception": name,
                              "detail": f"raise {name} (line {node.lineno})"})
    found.sort(key=lambda o: (o["line"], o["kind"], o.get("side", "")))
    return found


def _rules(target: Target, cards: list[RuleCard]) -> list[dict]:
    found: list[dict] = []
    for card in cards_for(target.node_id, cards):
        text = f"{card.rule_id}: {card.statement}"
        if not card.examples:
            found.append({"kind": "rule", "rule_id": card.rule_id, "detail": text})
        for index, example in enumerate(card.examples):
            found.append({"kind": "rule", "rule_id": card.rule_id, "example_index": index,
                          "detail": f"{text} — example: {example.input} → {example.output}"})
    return found


def build_obligations(target: Target, snapshot_dir: Path,
                      cards: list[RuleCard]) -> list[Obligation]:
    source = (Path(snapshot_dir) / target.file).read_text(encoding="utf-8-sig", errors="replace")
    function = _find_function(ast.parse(source), target)  # whole file: real line numbers
    items = [*_structural(function), *_rules(target, cards)]
    return [Obligation(id=f"O{n}", target=target.node_id, **item)
            for n, item in enumerate(items, start=1)]
