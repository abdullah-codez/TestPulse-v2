"""
TestPulse — RAG Engine (Qdrant Local)
Code-aware RAG (one chunk per knowledge-graph node) + Document RAG (business /
implementation docs), combined by the dual-pipeline retriever.
"""

from testpulse.kb.rag.chunker import (
    chunk_code,
    chunk_document,
    chunk_documents,
    chunk_markdown_file,
    chunk_repository,
)
from testpulse.kb.rag.embedder import get_embedding, get_embeddings
from testpulse.kb.rag.indexer import index_chunks, point_id_for
from testpulse.kb.rag.retriever import get_context_for_target, retrieve_context_artifacts

__all__ = [
    "chunk_code",
    "chunk_document",
    "chunk_documents",
    "chunk_markdown_file",
    "chunk_repository",
    "get_context_for_target",
    "get_embedding",
    "get_embeddings",
    "index_chunks",
    "point_id_for",
    "retrieve_context_artifacts",
]

