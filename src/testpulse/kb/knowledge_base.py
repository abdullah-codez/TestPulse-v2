"""
TestPulse — Common Knowledge Base

The shared understanding of a client repository, consumed by every component
(Component 1 agents today; Components 2 and 3 later):

  1. Knowledge Graph   — Tree-sitter + NetworkX structural graph of the whole repo
                         (symbols, calls, imports, routes, Depends providers, inheritance)
  2. Code-Aware RAG    — one vector chunk per graph node, keyed by the node ID
  3. Document RAG      — business / implementation documentation (repo docs and
                         externally supplied specs), chunked by section

Storage layout (TestPulse-owned, never inside the client repo):

  .testpulse/kb/<workspace_id>/
      graph.json         node-link knowledge graph
      ast_hashes.json    {node_id: sha256 logic fingerprint}
      GRAPH_REPORT.md    human-readable graph report
      manifest.json      build summary (KnowledgeBaseSummary)
  .testpulse/qdrant/     collections  tp_<workspace_id>_code  /  tp_<workspace_id>_docs

The workspace_id is derived from the absolute repo path, so several client repos can be
indexed side by side without their vectors ever mixing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import networkx as nx
import structlog

from testpulse.config import settings
from testpulse.kb.graph.graph_builder import (
    build_graph,
    export_graph_json,
    export_hashes_json,
    load_graph_json,
    load_hashes_json,
)
from testpulse.kb.graph.reporter import generate_report
from testpulse.kb.rag.chunker import chunk_code, chunk_documents
from testpulse.kb.rag.indexer import index_chunks
from testpulse.kb.rag.retriever import retrieve_context_artifacts
from testpulse.models import KnowledgeBaseSummary

logger = structlog.get_logger(__name__)


class KnowledgeBaseError(RuntimeError):
    """Raised when the knowledge base cannot be built or loaded safely."""


def compute_workspace_id(workspace_path: str | Path) -> str:
    """Stable 12-hex-char id for a repository path (case-insensitive on Windows paths)."""
    resolved = str(Path(workspace_path).resolve()).replace("\\", "/").lower()
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


class KnowledgeBase:
    """Builds, persists, and serves the common knowledge base for one client workspace."""

    def __init__(
        self,
        workspace_path: str | Path,
        *,
        extra_doc_paths: Iterable[str | Path] = (),
        kb_root: str | Path | None = None,
        qdrant_path: str | Path | None = None,
        embedder_fn: Callable[[list[str]], list[list[float]]] | None = None,
        query_embedder_fn: Callable[[str], list[float]] | None = None,
        workspace_id: str | None = None,
    ) -> None:
        self.workspace_path = Path(workspace_path).resolve()
        if not self.workspace_path.is_dir():
            raise KnowledgeBaseError(f"Workspace path does not exist or is not a directory: {self.workspace_path}")

        self.extra_doc_paths = [Path(p) for p in extra_doc_paths]
        # given when the code sits in a run's export of the repository (verify_change)
        self.workspace_id = workspace_id or compute_workspace_id(self.workspace_path)
        self.kb_dir = Path(kb_root or settings.kb_dir).resolve() / self.workspace_id
        self.qdrant_path = Path(qdrant_path or settings.qdrant_path).resolve()
        self.code_collection = f"tp_{self.workspace_id}_code"
        self.docs_collection = f"tp_{self.workspace_id}_docs"
        self.embedder_fn = embedder_fn
        self.query_embedder_fn = query_embedder_fn

        self._assert_outside_client_repo(self.kb_dir)
        self._assert_outside_client_repo(self.qdrant_path)

        self._graph: nx.DiGraph | None = None
        self._hashes: dict[str, str] | None = None

    # ------------------------------------------------------------------
    # Paths
    # ------------------------------------------------------------------

    @property
    def graph_path(self) -> Path:
        return self.kb_dir / "graph.json"

    @property
    def hashes_path(self) -> Path:
        return self.kb_dir / "ast_hashes.json"

    @property
    def report_path(self) -> Path:
        return self.kb_dir / "GRAPH_REPORT.md"

    @property
    def manifest_path(self) -> Path:
        return self.kb_dir / "manifest.json"

    def _assert_outside_client_repo(self, path: Path) -> None:
        """
        Inviolable Law 1: TestPulse never writes into the client's source tree.
        Writing is only allowed inside the repo when the path lives under a
        `.testpulse` directory (TestPulse-owned and excluded from scanning).
        """
        if _is_within(path, self.workspace_path):
            rel_parts = path.resolve().relative_to(self.workspace_path).parts
            if ".testpulse" not in rel_parts:
                raise KnowledgeBaseError(
                    f"Refusing to write knowledge-base artifacts inside the client repository: {path}"
                )

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def build(self, index: bool = True) -> KnowledgeBaseSummary:
        """
        Full (re)build: graph -> persisted artifacts -> code chunks + document chunks ->
        incremental vector sync (unchanged chunks are not re-embedded; deleted ones are pruned).
        Set `index=False` to build only the graph artifacts (no embedding calls).
        """
        log = logger.bind(workspace_id=self.workspace_id, workspace=str(self.workspace_path))
        log.info("kb.build.start")

        G, hashes = build_graph(self.workspace_path)
        self.kb_dir.mkdir(parents=True, exist_ok=True)
        export_graph_json(G, self.graph_path)
        export_hashes_json(hashes, self.hashes_path)
        generate_report(G, output_path=self.report_path)
        self._graph, self._hashes = G, hashes

        code_chunks = chunk_code(G, self.workspace_path)
        doc_chunks = chunk_documents(self.workspace_path, self.extra_doc_paths)
        external_docs = len({c["metadata"]["source_file"] for c in doc_chunks if c["metadata"].get("origin") == "external"})

        if index:
            index_chunks(code_chunks, collection_name=self.code_collection,
                         client_path=self.qdrant_path, embedder_fn=self.embedder_fn, prune=True)
            index_chunks(doc_chunks, collection_name=self.docs_collection,
                         client_path=self.qdrant_path, embedder_fn=self.embedder_fn, prune=True)

        summary = KnowledgeBaseSummary(
            workspace_path=str(self.workspace_path),
            workspace_id=self.workspace_id,
            kb_dir=str(self.kb_dir),
            files=sum(1 for _, d in G.nodes(data=True) if d.get("node_type") == "file"),
            symbols=sum(1 for _, d in G.nodes(data=True) if d.get("node_type") != "file"),
            edges=G.number_of_edges(),
            entry_points=sum(1 for _, d in G.nodes(data=True) if d.get("is_entry_point")),
            code_chunks=len(code_chunks),
            doc_chunks=len(doc_chunks),
            external_docs=external_docs,
            indexed=index,
            code_collection=self.code_collection,
            docs_collection=self.docs_collection,
            graph_path=str(self.graph_path),
            hashes_path=str(self.hashes_path),
            report_path=str(self.report_path),
            built_at=datetime.now(UTC),
        )
        self.manifest_path.write_text(summary.model_dump_json(indent=2), encoding="utf-8")
        log.info("kb.build.done", **summary.model_dump(include={"files", "symbols", "edges", "code_chunks", "doc_chunks"}))
        return summary

    # ------------------------------------------------------------------
    # Load / query
    # ------------------------------------------------------------------

    def is_built(self) -> bool:
        return self.graph_path.exists() and self.hashes_path.exists()

    @property
    def graph(self) -> nx.DiGraph:
        """The knowledge graph (loaded from disk on first access)."""
        if self._graph is None:
            if not self.graph_path.exists():
                raise KnowledgeBaseError(
                    f"Knowledge base not built for {self.workspace_path}. Call KnowledgeBase.build() first."
                )
            self._graph = load_graph_json(self.graph_path)
        return self._graph

    @property
    def hashes(self) -> dict[str, str]:
        if self._hashes is None:
            if not self.hashes_path.exists():
                raise KnowledgeBaseError("AST hashes missing. Call KnowledgeBase.build() first.")
            self._hashes = load_hashes_json(self.hashes_path)
        return self._hashes

    def manifest(self) -> dict[str, Any]:
        if not self.manifest_path.exists():
            return {}
        data: dict[str, Any] = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        return data

    def retrieve(
        self,
        target_node_id: str,
        hop_depth: int = 1,
        include_module_context: bool = False,
        max_dependency_chunks: int | None = None,
        docs_top_k: int | None = None,
    ) -> dict[str, Any]:
        """Dual-pipeline retrieval (code-aware RAG + document RAG) for one target."""
        return retrieve_context_artifacts(
            G=self.graph,
            target_node_id=target_node_id,
            hop_depth=hop_depth,
            collection_name=self.code_collection,
            docs_collection_name=self.docs_collection,
            client_path=self.qdrant_path,
            embedder_fn=self.query_embedder_fn,
            max_dependency_chunks=max_dependency_chunks,
            docs_top_k=docs_top_k,
            include_module_context=include_module_context,
        )
