"""Rank targets by risk: complexity, documented rules and callers (ARCHITECTURE §4)."""

from __future__ import annotations

import ast
import difflib
import math
import re
import textwrap
from pathlib import Path, PurePosixPath

import networkx as nx

from testpulse.kb.graph.queries import (
    behavioural_predecessors,
    behavioural_successors,
    is_trivial_function,
)
from testpulse.models import RuleCard, Target
from testpulse.prepare.rulebook import cards_for

_BOILERPLATE_MODULES = {"config", "settings", "migrations"}
_DB_MENTION = re.compile(r"session|database|(?<![a-z])db(?![a-z])", re.IGNORECASE)


def _is_session_provider(name: str, source: str) -> bool:
    """A generator that hands out a session or database connection (a FastAPI dependency)."""
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError:
        return False
    stack: list[ast.AST] = list(tree.body[0].body) if tree.body else []
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Yield | ast.YieldFrom):
            return bool(_DB_MENTION.search(f"{name}\n{source}"))
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))
    return False


def _excluded(attrs: dict, direct_rules: int, source_root: Path) -> bool:
    name = str(attrs.get("label", ""))
    if name.startswith("__") and name.endswith("__"):
        return True
    path = PurePosixPath(str(attrs.get("source_file", "")))
    if _BOILERPLATE_MODULES & {*path.parts[:-1], path.stem}:
        return True
    if not direct_rules and (name.startswith("_") or is_trivial_function(attrs)):
        return True
    lines = (source_root / path).read_text(encoding="utf-8", errors="replace").splitlines()
    source = "\n".join(lines[int(attrs["line_start"]) - 1 : int(attrs["line_end"])])
    return _is_session_provider(name, source)


def is_candidate(G: nx.DiGraph, node_id: str, cards: list[RuleCard], source_root: Path) -> bool:
    """A function the ranking would consider testing."""
    attrs = G.nodes[node_id]
    return (attrs.get("node_type") in ("function", "method") and not attrs.get("is_test")
            and not _excluded(attrs, len(cards_for(node_id, cards)), source_root))


def rank_targets(G: nx.DiGraph, cards: list[RuleCard], hashes: dict[str, str], max_targets: int,
                 explicit: list[str] | None = None, *, source_root: Path) -> list[Target]:
    """The riskiest `max_targets` functions, or exactly the `explicit` ones."""
    callables = {n for n, a in G.nodes(data=True) if a.get("node_type") in ("function", "method")}

    def build(node_id: str) -> Target:
        attrs = G.nodes[node_id]
        direct = [c.rule_id for c in cards_for(node_id, cards)]
        inherited = {c.rule_id for callee in behavioural_successors(G, node_id)
                     for c in cards_for(callee, cards)}
        callers = len(behavioural_predecessors(G, node_id))
        score = (int(attrs.get("cyclomatic_complexity") or 1)
                 * (1 + len(direct) + 0.5 * len(inherited))
                 * (1 + math.log2(1 + callers)))
        entry = bool(attrs.get("is_entry_point"))
        route = attrs.get("full_route_path") or attrs.get("route_path")
        return Target(
            node_id=node_id,
            scope="integration" if entry else "unit",
            score=round(score, 2),
            ast_hash=hashes.get(node_id, ""),
            file=str(attrs.get("source_file")),
            start_line=int(attrs["line_start"]),
            end_line=int(attrs["line_end"]),
            route=f"{attrs.get('http_method')} {route}" if entry else None,
            rule_ids=direct,
        )

    if explicit:
        unknown = [n for n in explicit if n not in callables]
        if unknown:
            close = difflib.get_close_matches(unknown[0], sorted(callables), n=3)
            hint = f" Did you mean: {', '.join(close)}?" if close else ""
            raise ValueError(f"unknown target(s): {', '.join(unknown)}. Targets are function or "
                             f"method ids like 'app/module.py::name'.{hint}")
        return [build(n) for n in dict.fromkeys(explicit)]

    targets = [build(n) for n in callables if is_candidate(G, n, cards, source_root)]
    targets.sort(key=lambda t: (-t.score, t.node_id))
    return targets[:max_targets]
