"""
TestPulse — Graph Queries & Target Selection
Adapted from Graphify (Graphify-Labs/graphify: analyze.py).
Provides God node discovery, circular import detection, unit/integration target selection,
and 2-hop blast radius computation.
"""

from __future__ import annotations

from typing import Any

import networkx as nx

from testpulse.kb.graph.cross_file_resolver import CALL_RELATIONS

# Builtin noise labels to exclude from God node ranking
_NOISE_LABELS: frozenset[str] = frozenset({
    "str", "int", "float", "bool", "dict", "list", "set", "tuple",
    "object", "None", "True", "False", "__init__", "Base", "BaseModel",
    "Settings", "APIRouter", "FastAPI", "AsyncSession", "Depends",
})


def _is_file_node(G: nx.DiGraph, node_id: str) -> bool:
    """True if node represents a file."""
    return G.nodes[node_id].get("node_type") == "file"


def god_nodes(G: nx.DiGraph, top_n: int = 10) -> list[dict[str, Any]]:
    """
    Returns the top_n most-connected real entities (functions, methods, classes)
    excluding file hub nodes and framework noise labels.
    """
    degree = dict(G.degree())
    sorted_nodes = sorted(degree.items(), key=lambda x: x[1], reverse=True)

    result: list[dict[str, Any]] = []
    for node_id, deg in sorted_nodes:
        if node_id not in G.nodes:
            continue
        attrs = G.nodes[node_id]
        if _is_file_node(G, node_id):
            continue
        label = attrs.get("label", "")
        if label in _NOISE_LABELS or label.startswith("__"):
            continue

        start = attrs.get("line_start", 0)
        end = attrs.get("line_end", 0)
        line_count = (end - start + 1) if (end and start) else 0

        result.append({
            "id": node_id,
            "symbol": label,
            "label": label,
            "node_type": attrs.get("node_type", "function"),
            "source_file": attrs.get("source_file", ""),
            "degree": deg,
            "in_degree": G.in_degree(node_id),
            "out_degree": G.out_degree(node_id),
            "cyclomatic_complexity": attrs.get("cyclomatic_complexity", 1),
            "line_start": start,
            "line_end": end,
            "line_count": line_count,
        })
        if len(result) >= top_n:
            break

    return result


def find_import_cycles(
    G: nx.DiGraph,
    max_cycle_length: int = 5,
    top_n: int = 20,
) -> list[dict[str, Any]]:
    """
    Detects circular import dependencies at the file level.
    Builds a directed file-level graph from 'imports_from' edges and discovers simple cycles.
    """
    file_graph = nx.DiGraph()

    for u, v, data in G.edges(data=True):
        if data.get("relation") != "imports_from":
            continue
        u_file = G.nodes.get(u, {}).get("source_file", u)
        v_file = G.nodes.get(v, {}).get("source_file", v)
        if u_file and v_file and u_file != v_file:
            file_graph.add_edge(u_file, v_file)

    if not file_graph.edges():
        return []

    cycles: list[list[str]] = []
    try:
        for cycle in nx.simple_cycles(file_graph, length_bound=max_cycle_length):
            if len(cycle) <= max_cycle_length:
                cycles.append(cycle)
            if len(cycles) >= top_n * 5:
                break
    except TypeError:
        # Compatibility with older networkx versions without length_bound
        for cycle in nx.simple_cycles(file_graph):
            if len(cycle) <= max_cycle_length:
                cycles.append(cycle)
            if len(cycles) >= top_n * 5:
                break

    # Sort by length and normalize cycles to deduplicate rotations
    cycles.sort(key=len)
    seen: set[tuple[str, ...]] = set()
    unique_cycles: list[list[str]] = []

    for cycle in cycles:
        if not cycle:
            continue
        min_idx = cycle.index(min(cycle))
        normalized = tuple(cycle[min_idx:] + cycle[:min_idx])
        if normalized not in seen:
            seen.add(normalized)
            unique_cycles.append(list(normalized))
            if len(unique_cycles) >= top_n:
                break

    return [
        {"cycle": c, "length": len(c), "description": " -> ".join(c + [c[0]])}
        for c in unique_cycles
    ]


def get_node_line_count(attrs: dict[str, Any]) -> int:
    """Safely extracts line count (line_end - line_start + 1) from node attributes."""
    start = attrs.get("line_start")
    end = attrs.get("line_end")
    if start is not None and end is not None:
        try:
            return max(0, int(end) - int(start) + 1)
        except (ValueError, TypeError):
            return 0
    return 0


def is_trivial_function(attrs: dict[str, Any]) -> bool:
    """
    Returns True if a node attribute dictionary represents a trivial function/method
    (cyclomatic_complexity <= 1 and line_count < 6).
    """
    if attrs.get("node_type") not in ("function", "method"):
        return False
    try:
        comp = int(attrs.get("cyclomatic_complexity", 1) or 1)
    except (ValueError, TypeError):
        comp = 1
    lines = get_node_line_count(attrs)
    return comp <= 1 and lines < 6


# Helper alias
is_trivial_node = is_trivial_function


def _edge_relations(data: dict[str, Any]) -> set[str]:
    """All relations carried by an edge (an edge may merge several relations)."""
    rels = data.get("relations")
    if isinstance(rels, list) and rels:
        return {str(r) for r in rels}
    return {str(data.get("relation", ""))}


def behavioural_predecessors(G: nx.DiGraph, node_id: str) -> list[str]:
    """Callers / dependants of node_id over behavioural edges (calls, depends_on)."""
    return [
        p for p in G.predecessors(node_id)
        if _edge_relations(G.edges[p, node_id]) & CALL_RELATIONS
    ]


def behavioural_successors(G: nx.DiGraph, node_id: str) -> list[str]:
    """Callees / injected providers of node_id over behavioural edges (calls, depends_on)."""
    return [
        s for s in G.successors(node_id)
        if _edge_relations(G.edges[node_id, s]) & CALL_RELATIONS
    ]


def _is_selectable(attrs: dict[str, Any]) -> bool:
    """Callable, non-test production code."""
    return attrs.get("node_type") in ("function", "method") and not attrs.get("is_test", False)


def select_unit_targets(G: nx.DiGraph, max_targets: int = 5) -> list[dict[str, Any]]:
    """
    Ranks business logic by complexity and behavioural centrality (bottom-up), filtering out:
    - trivial getters/setters (cyclomatic_complexity <= 1 and < 6 lines)
    - dunder methods and framework boilerplate labels
    - client test code (tests are read-only evidence, never targets)
    - FastAPI route handlers (those are integration targets, exercised top-down)
    """
    candidates: list[dict[str, Any]] = []

    for node_id, attrs in G.nodes(data=True):
        if not _is_selectable(attrs) or attrs.get("is_entry_point"):
            continue

        label = str(attrs.get("label", ""))
        if label.startswith("__") or label in _NOISE_LABELS:
            continue
        if is_trivial_function(attrs):
            continue

        try:
            complexity = int(attrs.get("cyclomatic_complexity", 1) or 1)
        except (ValueError, TypeError):
            complexity = 1
        line_count = get_node_line_count(attrs)

        callers = behavioural_predecessors(G, node_id)
        callees = behavioural_successors(G, node_id)
        in_deg = len(callers)
        out_deg = len(callees)
        score = (complexity * 2.0) + (in_deg * 1.5) + (out_deg * 1.0)

        candidates.append({
            "node_id": node_id,
            "symbol": label,
            "node_type": attrs.get("node_type"),
            "source_file": attrs.get("source_file", ""),
            "line_start": attrs.get("line_start", 0),
            "line_end": attrs.get("line_end", 0),
            "line_count": line_count,
            "cyclomatic_complexity": complexity,
            "in_degree": in_deg,
            "out_degree": out_deg,
            "score": score,
            "reason": f"Business logic complexity {complexity}, {in_deg} caller(s), {out_deg} callee(s)",
        })

    # Deterministic ordering: score desc, then node id
    candidates.sort(key=lambda x: (-x["score"], x["node_id"]))
    return candidates[:max_targets]


def downstream_closure(G: nx.DiGraph, node_id: str, max_depth: int = 3) -> list[tuple[str, int]]:
    """BFS over behavioural edges: [(node_id, hop_distance), ...] excluding the start node."""
    seen: dict[str, int] = {node_id: 0}
    frontier = [node_id]
    for depth in range(1, max_depth + 1):
        nxt: list[str] = []
        for cur in frontier:
            for succ in behavioural_successors(G, cur):
                if succ not in seen:
                    seen[succ] = depth
                    nxt.append(succ)
        frontier = nxt
    return [(n, d) for n, d in seen.items() if n != node_id]


def select_integration_targets(G: nx.DiGraph, max_targets: int = 5) -> list[dict[str, Any]]:
    """
    Identifies FastAPI entry points (top-down) and traces their multi-hop downstream
    flow (route -> providers -> services -> models) over behavioural edges.
    """
    targets: list[dict[str, Any]] = []

    for node_id, attrs in G.nodes(data=True):
        if not attrs.get("is_entry_point") or attrs.get("is_test", False):
            continue

        downstream: list[str] = []
        for succ, _depth in downstream_closure(G, node_id, max_depth=3):
            succ_attrs = G.nodes.get(succ, {})
            downstream.append(f"{succ_attrs.get('source_file', '')}::{succ_attrs.get('label', succ)}")

        targets.append({
            "node_id": node_id,
            "symbol": attrs.get("label", ""),
            "source_file": attrs.get("source_file", ""),
            "line_start": attrs.get("line_start"),
            "line_end": attrs.get("line_end"),
            "http_method": attrs.get("http_method", "GET"),
            "route_path": attrs.get("route_path", ""),
            "full_route_path": attrs.get("full_route_path") or attrs.get("route_path", ""),
            "dependencies": attrs.get("dependencies", []),
            "downstream_targets": downstream,
            "downstream_count": len(downstream),
        })

    # Richer integration scenarios first; stable tie-break on node id
    targets.sort(key=lambda x: (-x["downstream_count"], x["node_id"]))
    return targets[:max_targets]


def compute_blast_radius(G: nx.DiGraph, modified_nodes: list[str] | set[str]) -> set[str]:
    """
    Calculates the 2-hop blast radius of modified symbols for regression targeting:
    Radius = ModifiedNodes ∪ Callers²(in) ∪ Dependencies¹(out)

    Only behavioural edges (calls, depends_on) are traversed. Structural edges
    (contains / imports_from) are excluded: a file "containing" a function is not
    a caller, and pulling in every importer of that file would flood the radius.
    """
    radius: set[str] = set()

    for node in modified_nodes:
        if node not in G.nodes:
            continue
        radius.add(node)

        # Modified classes propagate through their methods' callers
        seeds = [node]
        if G.nodes[node].get("node_type") == "class":
            seeds += [
                m for m in G.successors(node)
                if "contains" in _edge_relations(G.edges[node, m])
            ]

        for seed in seeds:
            radius.add(seed)
            radius.update(behavioural_successors(G, seed))
            hop1 = behavioural_predecessors(G, seed)
            radius.update(hop1)
            for c1 in hop1:
                radius.update(behavioural_predecessors(G, c1))

    return radius
