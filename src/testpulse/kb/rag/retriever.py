"""
TestPulse — Dual-Pipeline RAG Retriever

"The graph tells you WHERE to look. RAG retrieves WHAT you need to read."

Pipeline A — Graph Walk (exact match, code-aware RAG):
  Walks the knowledge graph over BEHAVIOURAL edges (calls / depends_on) up to
  `hop_depth` in both directions, ranks neighbours by hop distance and edge confidence,
  adds the target's container-class skeleton (for methods) and optionally its module
  context (router declarations, globals), then fetches those exact chunks from Qdrant
  by deterministic point ID (uuid5(node_id)).

Pipeline B — Blindspot Sweeper (semantic match, document RAG):
  Embeds a query describing the target and runs a vector search restricted to
  DOCUMENT chunks (payload type == "text"), surfacing business rules that have no
  structural link to the code (e.g. "Discounts cannot exceed 50%").

Lazy-lock discipline: Qdrant is opened only around local reads and is closed before
the remote query-embedding call.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import networkx as nx
from qdrant_client import QdrantClient, models

from testpulse.config import settings
from testpulse.kb.rag.embedder import get_embeddings
from testpulse.kb.rag.indexer import point_id_for

_BEHAVIOURAL = frozenset({"calls", "depends_on"})


def _edge_relations(data: dict[str, Any]) -> set[str]:
    rels = data.get("relations")
    if isinstance(rels, list) and rels:
        return {str(r) for r in rels}
    return {str(data.get("relation", ""))}


def _resolve_target_node_id(G: nx.DiGraph, query_id: str) -> str:
    """
    Resolves query_id to an exact node_id in G.
    Accepts a full node id, a qualified name ('DiscountService.calculate_discount'),
    a scoped suffix ('DiscountService::calculate_discount') or a bare symbol name.
    Production code is preferred over client test code; callables over files.
    Returns query_id unchanged when nothing matches.
    """
    if query_id in G:
        return query_id

    def rank(node: str, attrs: dict[str, Any]) -> tuple[int, int, str]:
        node_type = attrs.get("node_type")
        type_rank = 0 if node_type in ("function", "method") else 1 if node_type == "class" else 2
        return (1 if attrs.get("is_test") else 0, type_rank, node)

    matches: list[tuple[tuple[int, int, str], str]] = []
    for node, attrs in G.nodes(data=True):
        if attrs.get("node_type") == "file":
            continue
        node_s = str(node)
        if (
            attrs.get("qualified_name") == query_id
            or attrs.get("label") == query_id
            or node_s.endswith(f"::{query_id}")
        ):
            matches.append((rank(node_s, attrs), node_s))

    if not matches:
        return query_id
    matches.sort()
    return matches[0][1]


def _graph_walk(
    G: nx.DiGraph,
    target: str,
    hop_depth: int,
) -> list[tuple[str, float]]:
    """
    Behavioural BFS (both directions). Returns [(node_id, rank)] where a lower rank is
    more relevant: hop distance, penalised for INFERRED edges.
    """
    if target not in G:
        return []
    best: dict[str, float] = {}
    frontier: dict[str, float] = {target: 0.0}
    for depth in range(1, max(1, hop_depth) + 1):
        nxt: dict[str, float] = {}
        for cur in frontier:
            neighbours: list[tuple[str, dict[str, Any]]] = []
            neighbours += [(p, G.edges[p, cur]) for p in G.predecessors(cur)]
            neighbours += [(s, G.edges[cur, s]) for s in G.successors(cur)]
            for nb, data in neighbours:
                if nb == target or not (_edge_relations(data) & _BEHAVIOURAL):
                    continue
                penalty = 0.0 if data.get("confidence") == "EXTRACTED" else 0.5
                score = depth + penalty
                if score < best.get(nb, float("inf")):
                    best[nb] = score
                    nxt[nb] = score
        frontier = nxt
    return sorted(best.items(), key=lambda kv: (kv[1], kv[0]))


def _container_ids(G: nx.DiGraph, target: str, include_module: bool) -> list[str]:
    """Container class skeleton (methods) and optionally the module-context chunk."""
    out: list[str] = []
    if target not in G:
        return out
    attrs = G.nodes[target]
    parent = attrs.get("parent_id")
    if parent and parent in G and G.nodes[parent].get("node_type") == "class":
        out.append(str(parent))
    if include_module:
        source_file = attrs.get("source_file")
        if source_file and source_file in G:
            out.append(str(source_file))
    return out


def _query_for_node(G: nx.DiGraph, node_id: str) -> str:
    attrs: dict[str, Any] = G.nodes.get(node_id, {})
    parts = [
        str(attrs.get("qualified_name") or attrs.get("label") or node_id),
        str(attrs.get("docstring") or ""),
    ]
    if attrs.get("is_entry_point"):
        parts.append(f"{attrs.get('http_method', '')} {attrs.get('full_route_path') or attrs.get('route_path', '')}")
    params = [p for p in attrs.get("parameters", []) if p not in ("self", "cls")]
    if params:
        parts.append("parameters: " + ", ".join(params))
    return " ".join(p for p in parts if p.strip()).strip() or node_id


def _doc_queries(G: nx.DiGraph, target: str, hop_depth: int) -> list[tuple[str, str]]:
    """
    Pipeline B queries: the target itself, then each callable it reaches (BFS over
    calls/depends_on, up to `hop_depth`, nearest first). A function that delegates rules to
    helpers (price_order -> tax_cents) is only covered by the docs of those helpers.
    """
    queries = [(target, _query_for_node(G, target))]
    seen = {target}
    providers: list[str] = []  # Depends() providers (plumbing) are queried last
    frontier = [target]
    for _ in range(max(1, hop_depth)):
        nxt: list[str] = []
        for node in frontier:
            for succ in sorted(G.successors(node)):
                if succ in seen:
                    continue
                rels = _edge_relations(G.get_edge_data(node, succ) or {})
                if "calls" in rels:
                    seen.add(succ)
                    nxt.append(succ)
                elif "depends_on" in rels and succ not in providers:
                    providers.append(succ)
        frontier = nxt
        for node in nxt:
            attrs = G.nodes.get(node, {})
            if attrs.get("node_type") in ("function", "method") and not attrs.get("is_test"):
                queries.append((node, _query_for_node(G, node)))
    queries.extend((n, _query_for_node(G, n)) for n in providers if n not in seen)
    return queries[: 1 + settings.rag_docs_callee_queries]


def retrieve_context_artifacts(
    G: nx.DiGraph,
    target_node_id: str,
    hop_depth: int = 1,
    collection_name: str = "testpulse_codebase",
    client_path: str | Path | None = None,
    embedder_fn: Callable[[str], list[float]] | None = None,
    docs_collection_name: str | None = None,
    max_dependency_chunks: int | None = None,
    docs_top_k: int | None = None,
    include_module_context: bool = False,
) -> dict[str, Any]:
    """
    Dual-Pipeline Context Artifact Retriever. Returns:
      focal_chunk:          exact chunk of the canonical target node ("" if not indexed)
      dependency_chunks:    Pipeline A code chunks (container/module context first, then by hop rank)
      dependency_node_ids:  node ids matching dependency_chunks (provenance)
      test_evidence_chunks: client test code reached by the walk (read-only secondary evidence)
      descriptive_chunks:   Pipeline B document chunks
      descriptive_refs:     [{"node_id", "source_file", "section", "score"}] for descriptive_chunks

    `collection_name` holds code chunks. `docs_collection_name` holds document chunks; when
    omitted the code collection is searched with a `type == "text"` filter (single-collection mode).
    """
    canonical_target = _resolve_target_node_id(G, target_node_id)
    target_path = Path(client_path or settings.qdrant_path)
    max_deps = settings.rag_max_dependency_chunks if max_dependency_chunks is None else max_dependency_chunks
    top_k = settings.rag_docs_top_k if docs_top_k is None else docs_top_k
    docs_collection = docs_collection_name or collection_name

    result: dict[str, Any] = {
        "focal_chunk": "",
        "dependency_chunks": [],
        "dependency_node_ids": [],
        "test_evidence_chunks": [],
        "descriptive_chunks": [],
        "descriptive_refs": [],
    }

    # Pipeline A scope (pure graph computation, no I/O)
    containers = _container_ids(G, canonical_target, include_module_context)
    walked = _graph_walk(G, canonical_target, hop_depth)
    ordered_ids = [canonical_target, *containers, *[n for n, _ in walked if n not in containers]]

    # ------------------------------------------------------------------
    # Pipeline A: exact fetch by deterministic point id (short-lived client)
    # ------------------------------------------------------------------
    code_present = docs_present = False
    payload_by_node: dict[str, dict[str, Any]] = {}
    client = QdrantClient(path=str(target_path))
    try:
        code_present = client.collection_exists(collection_name)
        docs_present = client.collection_exists(docs_collection)
        if code_present and ordered_ids:
            records = client.retrieve(
                collection_name=collection_name,
                ids=[point_id_for(n) for n in ordered_ids],
                with_payload=True,
                with_vectors=False,
            )
            for r in records:
                payload = r.payload or {}
                payload_by_node[str(payload.get("node_id", ""))] = payload
    finally:
        client.close()

    if not code_present and not docs_present:
        return result

    pipeline_a_ids: list[str] = []
    focal_payload = payload_by_node.get(canonical_target)
    if focal_payload is not None:
        result["focal_chunk"] = str(focal_payload.get("text_content", ""))
        pipeline_a_ids.append(canonical_target)

    for nid in ordered_ids[1:]:
        payload = payload_by_node.get(nid)
        if payload is None:
            continue
        pipeline_a_ids.append(nid)
        text = str(payload.get("text_content", ""))
        if payload.get("is_test"):
            if len(result["test_evidence_chunks"]) < 2:
                result["test_evidence_chunks"].append(text)
            continue
        if len(result["dependency_chunks"]) < max_deps:
            result["dependency_chunks"].append(text)
            result["dependency_node_ids"].append(nid)

    # ------------------------------------------------------------------
    # Pipeline B: semantic document sweep
    # ------------------------------------------------------------------
    if not docs_present or top_k <= 0:
        return result

    queries = _doc_queries(G, canonical_target, hop_depth)
    # Remote call happens with the Qdrant client CLOSED
    if embedder_fn is not None:
        query_vectors = [embedder_fn(q) for _, q in queries]
    else:
        query_vectors = get_embeddings([q for _, q in queries], input_type="query")

    doc_filter = models.Filter(
        must=[models.FieldCondition(key="type", match=models.MatchValue(value="text"))],
        must_not=(
            [models.FieldCondition(key="node_id", match=models.MatchAny(any=pipeline_a_ids))]
            if pipeline_a_ids and docs_collection == collection_name
            else None
        ),
    )

    hits_per_query: list[list[Any]] = []
    client = QdrantClient(path=str(target_path))
    try:
        for vector in query_vectors:
            hits_per_query.append(client.query_points(
                collection_name=docs_collection,
                query=vector,
                query_filter=doc_filter,
                limit=top_k,
                with_payload=True,
            ).points)
    finally:
        client.close()

    # Merge: the target's own top_k first, then the best unseen hit of each callee query
    max_docs = max(top_k, settings.rag_docs_max)
    selected: list[tuple[Any, str]] = []
    seen: set[str] = set()

    def take(point: Any, origin: str) -> bool:
        payload = point.payload or {}
        node_id = str(payload.get("node_id", ""))
        if "text_content" not in payload or node_id in seen:
            return False
        seen.add(node_id)
        selected.append((point, origin))
        return True

    for point in hits_per_query[0]:
        if len(selected) >= top_k:
            break
        take(point, queries[0][0])
    for (origin, _), hits in zip(queries[1:], hits_per_query[1:], strict=True):
        if len(selected) >= max_docs:
            break
        for point in hits:
            if take(point, origin):
                break

    for point, origin in selected:
        payload = point.payload or {}
        result["descriptive_chunks"].append(str(payload["text_content"]))
        result["descriptive_refs"].append({
            "node_id": str(payload.get("node_id", "")),
            "source_file": str(payload.get("source_file", "")),
            "section": str(payload.get("section_path") or payload.get("section", "")),
            "score": float(point.score),
            "query": origin,
        })

    return result


def get_context_for_target(
    G: nx.DiGraph,
    target_node_id: str,
    hop_depth: int = 1,
    collection_name: str = "testpulse_codebase",
    client_path: str | Path | None = None,
    embedder_fn: Callable[[str], list[float]] | None = None,
    docs_collection_name: str | None = None,
) -> str:
    """
    Dual-Pipeline Context Retriever:
    Combines Pipeline A (Graph Walk) and Pipeline B (Blindspot Sweeper)
    into a unified context string separated by '\\n\\n---\\n\\n'.
    """
    artifacts = retrieve_context_artifacts(
        G=G,
        target_node_id=target_node_id,
        hop_depth=hop_depth,
        collection_name=collection_name,
        client_path=client_path,
        embedder_fn=embedder_fn,
        docs_collection_name=docs_collection_name,
    )
    combined: list[str] = []
    if artifacts["focal_chunk"].strip():
        combined.append(artifacts["focal_chunk"].strip())
    combined.extend(t.strip() for t in artifacts["dependency_chunks"] if t.strip())
    combined.extend(t.strip() for t in artifacts["descriptive_chunks"] if t.strip())
    return "\n\n---\n\n".join(combined)
