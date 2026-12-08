"""
TestPulse — Code facts for context bundles (deterministic, no LLM).

Fills the gaps found in the first live evaluation:
- module-level constants a target (or its callees) reads, e.g. TAX_RATE_BPS,
  FREE_SHIPPING_THRESHOLD_CENTS, ALLOWED_TRANSITIONS — without them the Planner cannot
  tell whether code and documentation disagree;
- the classes a target constructs or receives (ORM models, enums, request schemas), so
  test inputs can be built with the real constructors;
- test-harness facts for the Writer: where the FastAPI app object lives, the DB-session
  dependency to override, the ORM declarative base, and environment variables read.

Python only (Phase 1 scope). All reads are from the client repository and never write.
"""

from __future__ import annotations

import ast
import re
import textwrap
from functools import lru_cache
from pathlib import Path
from typing import Any

import networkx as nx

_MAX_CONSTANT_LINES = 15
_MAX_CLASS_LINES = 60
_ENV_READ = re.compile(r"""os\.(?:environ\.get|getenv)\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']|os\.environ\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\]""")


@lru_cache(maxsize=256)
def _read(path_str: str) -> str:
    try:
        return Path(path_str).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def _span(source: str, start: int, end: int, max_lines: int) -> str:
    lines = source.splitlines()[start - 1 : end]
    if len(lines) > max_lines:
        lines = [*lines[:max_lines], f"    # ... ({len(lines) - max_lines} more lines)"]
    return "\n".join(lines)


def module_globals(source: str) -> dict[str, str]:
    """Top-level assignments: name -> full source lines (comments on those lines kept)."""
    tree = _parse(source)
    found: dict[str, str] = {}
    if tree is None:
        return found
    for stmt in tree.body:
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        for target in targets:
            if isinstance(target, ast.Name):
                found[target.id] = _span(source, stmt.lineno, stmt.end_lineno or stmt.lineno, _MAX_CONSTANT_LINES)
    return found


def module_imports(source: str) -> dict[str, tuple[str, str, int]]:
    """`from X import a as b` -> {b: (X, a, level)}."""
    tree = _parse(source)
    found: dict[str, tuple[str, str, int]] = {}
    if tree is None:
        return found
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module is not None:
            for alias in stmt.names:
                found[alias.asname or alias.name] = (stmt.module, alias.name, stmt.level)
    return found


def referenced_names(code: str) -> set[str]:
    """Identifiers read by a code snippet (Name loads and the roots of attribute chains)."""
    tree = _parse(textwrap.dedent(code))
    if tree is None:
        return set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", code))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
    return names


def _node_source(G: nx.DiGraph, workspace: Path, node_id: str) -> str:
    attrs: dict[str, Any] = G.nodes.get(node_id, {})
    rel = str(attrs.get("source_file") or "")
    if not rel:
        return ""
    source = _read(str(workspace / rel))
    start, end = int(attrs.get("line_start") or 0), int(attrs.get("line_end") or 0)
    if not source or start <= 0:
        return ""
    return "\n".join(source.splitlines()[start - 1 : end])


def _module_files(G: nx.DiGraph) -> dict[str, str]:
    """dotted module path -> repo-relative file."""
    mapping: dict[str, str] = {}
    for _, attrs in G.nodes(data=True):
        if attrs.get("node_type") == "file" and attrs.get("module_path"):
            mapping[str(attrs["module_path"])] = str(attrs.get("source_file") or "")
    return mapping


def collect_module_constants(G: nx.DiGraph, workspace: Path, node_ids: list[str]) -> list[str]:
    """
    Module-level constants read by the given functions, resolved through same-module
    globals and `from X import NAME` imports. Returns '# <file>\\n<assignment>' snippets.
    Functions and classes are excluded (they are graph nodes with their own chunks).
    """
    module_files = _module_files(G)
    graph_symbols = {
        (str(a.get("source_file")), str(a.get("label")))
        for _, a in G.nodes(data=True)
        if a.get("node_type") in ("class", "function")
    }
    out: list[str] = []
    seen: set[tuple[str, str]] = set()

    def add(rel_file: str, name: str, depth: int = 0) -> None:
        if depth > 2 or (rel_file, name) in seen or (rel_file, name) in graph_symbols:
            return
        source = _read(str(workspace / rel_file))
        globals_ = module_globals(source)
        if name in globals_:
            seen.add((rel_file, name))
            out.append(f"# {rel_file}\n{globals_[name]}")
            return
        imported = module_imports(source).get(name)
        if imported is not None:
            module, original, _level = imported
            target_file = module_files.get(module)
            if target_file:
                add(target_file, original, depth + 1)

    for node_id in node_ids:
        attrs = G.nodes.get(node_id, {})
        if attrs.get("node_type") not in ("function", "method"):
            continue
        rel_file = str(attrs.get("source_file") or "")
        for name in sorted(referenced_names(_node_source(G, workspace, node_id))):
            add(rel_file, name)
    return out


def _class_nodes_by_label(G: nx.DiGraph) -> dict[str, list[str]]:
    by_label: dict[str, list[str]] = {}
    for node_id, attrs in G.nodes(data=True):
        if attrs.get("node_type") == "class" and not attrs.get("is_test"):
            by_label.setdefault(str(attrs.get("label")), []).append(node_id)
    return by_label


def orm_model_ids(G: nx.DiGraph) -> list[str]:
    """Classes inheriting (directly or transitively) from a SQLAlchemy declarative base."""
    bases = [
        n for n, a in G.nodes(data=True)
        if a.get("node_type") == "class" and any("DeclarativeBase" in str(b) for b in a.get("bases") or [])
    ]
    models: list[str] = []
    for base in bases:
        for node in nx.ancestors(G.subgraph([n for n, a in G.nodes(data=True) if a.get("node_type") == "class"]), base):
            data = G.get_edge_data(node, base) or {}
            if node not in models and (data or nx.has_path(G, node, base)):
                models.append(node)
    return sorted(models)


def collect_type_context(G: nx.DiGraph, workspace: Path, target: str, include_orm_models: bool) -> list[str]:
    """
    Source of the classes the target refers to (signature annotations and body), resolved by
    same-file definition or import; plus every ORM model when `include_orm_models`
    (integration tests must seed rows). Returns '# <file> (Lx-Ly)\\n<source>' snippets.
    """
    attrs: dict[str, Any] = G.nodes.get(target, {})
    rel_file = str(attrs.get("source_file") or "")
    file_source = _read(str(workspace / rel_file))
    imports = module_imports(file_source)
    by_label = _class_nodes_by_label(G)
    module_files = _module_files(G)

    wanted: list[str] = []
    for name in sorted(referenced_names(_node_source(G, workspace, target))):
        candidates = by_label.get(name, [])
        same_file = [c for c in candidates if G.nodes[c].get("source_file") == rel_file]
        chosen = same_file[0] if same_file else None
        if chosen is None and name in imports:
            target_file = module_files.get(imports[name][0])
            chosen = next((c for c in by_label.get(imports[name][1], []) if G.nodes[c].get("source_file") == target_file), None)
        if chosen and chosen not in wanted:
            wanted.append(chosen)
    if include_orm_models:
        wanted.extend(m for m in orm_model_ids(G) if m not in wanted)

    out: list[str] = []
    for class_id in wanted[:12]:
        c = G.nodes[class_id]
        source = _read(str(workspace / str(c.get("source_file"))))
        start, end = int(c.get("line_start") or 0), int(c.get("line_end") or 0)
        if source and start > 0:
            out.append(f"# {c.get('source_file')} (L{start}-L{end})\n{_span(source, start, end, _MAX_CLASS_LINES)}")
    return out


def derive_test_harness(G: nx.DiGraph, workspace: Path) -> dict[str, str]:
    """
    Facts a test writer needs to execute the code: app object, DB dependency, ORM base,
    environment variables the application reads. Empty values are omitted.
    """
    harness: dict[str, str] = {}
    env_vars: set[str] = set()
    for _, attrs in G.nodes(data=True):
        if attrs.get("node_type") != "file" or attrs.get("is_test") or attrs.get("language") != "python":
            continue
        source = _read(str(workspace / str(attrs.get("source_file"))))
        module = str(attrs.get("module_path") or "")
        app_match = re.search(r"^(\w+)\s*(?::\s*\w+\s*)?=\s*FastAPI\(", source, re.MULTILINE)
        if app_match and "app_object" not in harness:
            harness["app_object"] = f"{module}:{app_match.group(1)}"
        for match in _ENV_READ.finditer(source):
            env_vars.add(match.group(1) or match.group(2))

    # The DB session dependency: the most-depended-on generator provider
    providers: dict[str, int] = {}
    for _u, v, data in G.edges(data=True):
        rels = set(data.get("relations") or [data.get("relation")])
        if "depends_on" in rels:
            providers[v] = providers.get(v, 0) + 1
    for provider, _count in sorted(providers.items(), key=lambda kv: -kv[1]):
        source = _node_source(G, workspace, provider)
        if re.search(r"\byield\b", source) and re.search(r"[Ss]ession", source):
            a = G.nodes[provider]
            harness["db_dependency"] = f"{a.get('module_path')}:{a.get('label')}"
            break

    for _, a in G.nodes(data=True):
        if a.get("node_type") == "class" and any("DeclarativeBase" in str(b) for b in a.get("bases") or []):
            harness["orm_base"] = f"{a.get('module_path')}:{a.get('label')}"
            break
    models = orm_model_ids(G)
    if models:
        harness["orm_models"] = ", ".join(f"{G.nodes[m].get('module_path')}:{G.nodes[m].get('label')}" for m in models)
    if env_vars:
        harness["env_vars_read"] = ", ".join(sorted(env_vars))
    return harness
