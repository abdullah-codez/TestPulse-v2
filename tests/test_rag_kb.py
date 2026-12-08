"""
Code-aware RAG + Document RAG + Common Knowledge Base tests.

Verifies:
- code chunks: class skeletons, module-context chunks, route/callee headers
- document chunks: fenced-code-aware headings, breadcrumbs, unique ids, size splitting,
  external business docs, non-doc .txt filtering
- incremental indexing (unchanged chunks are not re-embedded), pruning, duplicate ids,
  embedding-dimension rebuild
- Pipeline B returns DOCUMENT chunks only, never code
- KnowledgeBase build/load/retrieve, workspace isolation, and client-repo inviolability
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from qdrant_client import QdrantClient

from testpulse.kb.graph.graph_builder import build_graph
from testpulse.kb.knowledge_base import KnowledgeBase, KnowledgeBaseError, compute_workspace_id
from testpulse.kb.rag.chunker import chunk_code, chunk_documents, chunk_markdown_file
from testpulse.kb.rag.indexer import index_chunks
from testpulse.kb.rag.retriever import retrieve_context_artifacts

FIXTURE_PATH = Path("tests/fixtures/sample_fastapi").resolve()
CALC = "services/discount_service.py::DiscountService::calculate_discount"


class CountingEmbedder:
    """Deterministic 8-d embedder that records how many texts it embedded."""

    def __init__(self, dim: int = 8) -> None:
        self.dim = dim
        self.embedded: list[str] = []

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.embedded.extend(texts)
        return [self.vector(t) for t in texts]

    def vector(self, text: str) -> list[float]:
        t = text.lower()
        vec = [0.0] * self.dim
        if "discount" in t or "50%" in t:
            vec[0], vec[1] = 1.0, 0.5
        elif "order" in t or "customer" in t:
            vec[2], vec[3] = 1.0, 0.5
        else:
            digest = hashlib.md5(t.encode("utf-8")).digest()
            vec = [digest[i] / 255.0 for i in range(self.dim)]
        norm = sum(x * x for x in vec) ** 0.5 or 1.0
        return [x / norm for x in vec]

    def single(self, text: str) -> list[float]:
        return self.vector(text)


def _chunk(node_id: str, text: str, kind: str = "code") -> dict[str, Any]:
    return {"node_id": node_id, "text_content": text, "metadata": {"type": kind}}


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


# ---------------------------------------------------------------------------
# Code-aware chunks
# ---------------------------------------------------------------------------

def test_class_chunk_is_a_skeleton_and_method_chunks_have_headers() -> None:
    G, _ = build_graph(FIXTURE_PATH)
    chunks = {c["node_id"]: c for c in chunk_code(G, FIXTURE_PATH)}

    cls = chunks["services/discount_service.py::DiscountService"]["text_content"]
    assert "class DiscountService" in cls
    assert "def calculate_discount(" in cls
    assert "discount = total_amount * 0.50" not in cls, "method bodies must be elided from the class skeleton"
    assert "..." in cls

    calc = chunks[CALC]["text_content"]
    assert "# Kind: method" in calc
    assert "# Import: from services.discount_service import DiscountService" in calc
    assert "discount = total_amount * 0.50" in calc

    route = chunks["routes/orders.py::create_order"]["text_content"]
    assert "# Route: POST /orders/" in route
    assert "DiscountService.calculate_discount" in route  # callee header


def test_module_context_chunk_keeps_router_and_globals() -> None:
    G, _ = build_graph(FIXTURE_PATH)
    chunks = {c["node_id"]: c for c in chunk_code(G, FIXTURE_PATH)}
    module = chunks["routes/orders.py"]
    assert module["metadata"]["node_type"] == "module"
    text = module["text_content"]
    assert 'router = APIRouter(prefix="/orders"' in text
    assert "_ORDER_DB" in text
    assert "global _ORDER_COUNTER" not in text  # function bodies elided


# ---------------------------------------------------------------------------
# Document chunks
# ---------------------------------------------------------------------------

def test_markdown_ignores_headings_inside_code_fences_and_dedupes_ids(tmp_path: Path) -> None:
    md = tmp_path / "SPEC.md"
    md.write_text(
        "# Pricing\nIntro.\n\n## Example\n```python\n# not a heading\nx = 1\n```\n\n"
        "## Rules\nCap is 50%.\n\n### Example\nSecond example.\n\n## Example\nThird.\n",
        encoding="utf-8",
    )
    chunks = chunk_markdown_file(md, "SPEC.md")
    sections = [c["metadata"]["section"] for c in chunks]
    assert "not a heading" not in sections
    assert sections == ["Pricing", "Example", "Rules", "Example", "Example"]
    ids = [c["node_id"] for c in chunks]
    assert len(ids) == len(set(ids)), "duplicate headings must yield unique chunk ids"
    assert chunks[3]["metadata"]["section_path"] == "Pricing > Rules > Example"
    assert "# not a heading" in chunks[1]["text_content"]


def test_oversized_section_is_split_on_paragraphs(tmp_path: Path) -> None:
    md = tmp_path / "BIG.md"
    paragraphs = "\n\n".join(f"Paragraph {i} " + "word " * 60 for i in range(10))
    md.write_text(f"# Big\n{paragraphs}\n", encoding="utf-8")
    chunks = chunk_markdown_file(md, "BIG.md", max_chars=800)
    assert len(chunks) > 1
    assert len({c["node_id"] for c in chunks}) == len(chunks)
    assert all(c["metadata"]["section"] == "Big" for c in chunks)


def test_chunk_documents_includes_external_business_docs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# App\nHello.\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("fastapi==0.1\n", encoding="utf-8")
    (repo / "NOTES.txt").write_text("Refunds are allowed within 30 days.\n", encoding="utf-8")
    ext = tmp_path / "business"
    ext.mkdir()
    (ext / "pricing_policy.md").write_text("# Policy\nVIP discount is 15%.\n", encoding="utf-8")

    chunks = chunk_documents(repo, [ext])
    files = {c["metadata"]["source_file"] for c in chunks}
    assert files == {"README.md", "NOTES.txt", "external/pricing_policy.md"}
    external = [c for c in chunks if c["metadata"]["origin"] == "external"]
    assert external and "VIP discount is 15%" in external[0]["text_content"]


# ---------------------------------------------------------------------------
# Incremental indexer
# ---------------------------------------------------------------------------

def test_reindex_only_embeds_changed_chunks_and_prunes_stale(tmp_path: Path) -> None:
    qdrant = tmp_path / "q"
    embedder = CountingEmbedder()
    chunks = [_chunk("a", "alpha"), _chunk("b", "beta"), _chunk("c", "gamma")]

    assert index_chunks(chunks, "col", qdrant, embedder, prune=True) == 3
    assert len(embedder.embedded) == 3

    embedder.embedded.clear()
    index_chunks(chunks, "col", qdrant, embedder, prune=True)
    assert embedder.embedded == [], "unchanged chunks must not be re-embedded"

    changed = [_chunk("a", "alpha v2"), _chunk("b", "beta")]  # c deleted
    index_chunks(changed, "col", qdrant, embedder, prune=True)
    assert embedder.embedded == ["alpha v2"]

    client = QdrantClient(path=str(qdrant))
    try:
        assert client.count("col").count == 2
    finally:
        client.close()


def test_duplicate_chunk_ids_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Duplicate chunk node_id"):
        index_chunks([_chunk("a", "x"), _chunk("a", "y")], "col", tmp_path / "q", CountingEmbedder())


def test_embedding_dimension_change_rebuilds_collection(tmp_path: Path) -> None:
    qdrant = tmp_path / "q"
    index_chunks([_chunk("a", "alpha"), _chunk("b", "beta")], "col", qdrant, CountingEmbedder(dim=8))
    bigger = CountingEmbedder(dim=16)
    index_chunks([_chunk("a", "alpha v2"), _chunk("b", "beta")], "col", qdrant, bigger)
    assert sorted(bigger.embedded) == ["alpha v2", "beta"], "all chunks must be re-embedded in the new space"
    client = QdrantClient(path=str(qdrant))
    try:
        info = client.get_collection("col")
        assert info.config.params.vectors.size == 16  # type: ignore[union-attr]
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Retriever
# ---------------------------------------------------------------------------

def test_pipeline_b_returns_only_document_chunks(tmp_path: Path) -> None:
    G, _ = build_graph(FIXTURE_PATH)
    embedder = CountingEmbedder()
    qdrant = tmp_path / "q"
    # Single-collection mode: code + docs together. Many code chunks mention "discount" and
    # would outrank docs on similarity; Pipeline B must still return text chunks only.
    index_chunks(chunk_code(G, FIXTURE_PATH) + chunk_documents(FIXTURE_PATH), "mixed", qdrant, embedder)

    artifacts = retrieve_context_artifacts(
        G, CALC, hop_depth=1, collection_name="mixed", client_path=qdrant,
        embedder_fn=embedder.single, docs_top_k=3,
    )
    assert artifacts["descriptive_chunks"]
    assert all(c.startswith("# [TestPulse Descriptive Chunk]") for c in artifacts["descriptive_chunks"])
    assert any("Discounts cannot exceed 50%" in c for c in artifacts["descriptive_chunks"])
    assert artifacts["descriptive_refs"][0]["source_file"] == "README.md"
    # Pipeline A: container skeleton first, caller included, no file-node noise
    assert artifacts["dependency_node_ids"][0] == "services/discount_service.py::DiscountService"
    assert "routes/orders.py::create_order" in artifacts["dependency_node_ids"]
    assert "routes/orders.py" not in artifacts["dependency_node_ids"]


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------

@pytest.fixture
def built_kb(tmp_path: Path) -> KnowledgeBase:
    embedder = CountingEmbedder()
    kb = KnowledgeBase(
        FIXTURE_PATH,
        kb_root=tmp_path / "kb",
        qdrant_path=tmp_path / "qdrant",
        embedder_fn=embedder,
        query_embedder_fn=embedder.single,
    )
    kb.build()
    return kb


def test_knowledge_base_build_persists_artifacts(built_kb: KnowledgeBase) -> None:
    manifest = built_kb.manifest()
    assert manifest["workspace_id"] == compute_workspace_id(FIXTURE_PATH)
    assert manifest["entry_points"] == 3
    assert manifest["code_chunks"] > 0 and manifest["doc_chunks"] > 0
    assert built_kb.graph_path.exists() and built_kb.hashes_path.exists() and built_kb.report_path.exists()
    assert built_kb.code_collection.endswith("_code") and built_kb.docs_collection.endswith("_docs")

    # Reload from disk in a fresh instance
    fresh = KnowledgeBase(FIXTURE_PATH, kb_root=built_kb.kb_dir.parent, qdrant_path=built_kb.qdrant_path)
    assert fresh.is_built()
    assert CALC in fresh.graph


def test_knowledge_base_retrieve_uses_both_rags(built_kb: KnowledgeBase) -> None:
    artifacts = built_kb.retrieve(CALC, hop_depth=1)
    assert "def calculate_discount" in artifacts["focal_chunk"]
    assert any("Discounts cannot exceed 50%" in c for c in artifacts["descriptive_chunks"])


def test_knowledge_base_never_writes_into_client_repo(tmp_path: Path) -> None:
    repo = tmp_path / "client"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("def add(a, b):\n    if a:\n        return a + b\n    return b\n", encoding="utf-8")
    (repo / "README.md").write_text("# Rules\nadd() sums numbers.\n", encoding="utf-8")
    before = _tree_digest(repo)

    embedder = CountingEmbedder()
    kb = KnowledgeBase(repo, kb_root=tmp_path / "kb", qdrant_path=tmp_path / "q",
                       embedder_fn=embedder, query_embedder_fn=embedder.single)
    kb.build()
    kb.retrieve("add")

    assert _tree_digest(repo) == before

    with pytest.raises(KnowledgeBaseError, match="inside the client repository"):
        KnowledgeBase(repo, kb_root=repo / "kb_out")


def test_workspaces_are_isolated(tmp_path: Path) -> None:
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    for repo, body in ((repo_a, "return 1"), (repo_b, "return 2")):
        repo.mkdir()
        (repo / "m.py").write_text(f"def f():\n    {body}\n", encoding="utf-8")
    kb_a = KnowledgeBase(repo_a, kb_root=tmp_path / "kb", qdrant_path=tmp_path / "q", embedder_fn=CountingEmbedder())
    kb_b = KnowledgeBase(repo_b, kb_root=tmp_path / "kb", qdrant_path=tmp_path / "q", embedder_fn=CountingEmbedder())
    assert kb_a.code_collection != kb_b.code_collection
    kb_a.build()
    kb_b.build()

    client = QdrantClient(path=str(tmp_path / "q"))
    try:
        assert client.count(kb_a.code_collection).count == client.count(kb_b.code_collection).count
        records, _ = client.scroll(kb_a.code_collection, with_payload=True, limit=10)
        assert all("return 1" in str((r.payload or {}).get("text_content", "")) for r in records if (r.payload or {}).get("node_id") == "m.py::f")
    finally:
        client.close()


def test_build_without_index_makes_no_embedding_calls(tmp_path: Path) -> None:
    embedder = CountingEmbedder()
    kb = KnowledgeBase(FIXTURE_PATH, kb_root=tmp_path / "kb", qdrant_path=tmp_path / "q", embedder_fn=embedder)
    summary = kb.build(index=False)
    assert summary.indexed is False
    assert embedder.embedded == []
    assert kb.graph_path.exists()
