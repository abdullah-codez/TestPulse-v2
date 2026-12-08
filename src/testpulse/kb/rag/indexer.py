"""
TestPulse — Lazy, Incremental Qdrant Indexer
Indexes code-aware and document chunks into Qdrant Local Mode.

Guarantees:
- CRITICAL FILE LOCK DISCIPLINE: the QdrantClient is opened only for short local
  operations and closed in `finally`. It is NEVER held open during remote embedding
  calls, at FastAPI startup, or as a global singleton.
- Deterministic point IDs: uuid5(node_id) — the same graph node always maps to the same point.
- Incremental: each point stores a `content_hash`; unchanged chunks are not re-embedded
  (saves remote embedding cost on every re-index).
- Optional pruning: when the caller passes the FULL corpus (`prune=True`), points whose
  node_id no longer exists (deleted functions / docs) are removed, so retrieval never
  serves stale code.
- Embedding model changes (vector dimension mismatch) trigger a clean collection rebuild;
  the stored hash also covers the embedding model + task prefix, so switching models with
  the same dimension still re-embeds every chunk.
"""

from __future__ import annotations

import uuid
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog
from qdrant_client import QdrantClient, models

from testpulse.config import settings
from testpulse.kb.rag.chunker import content_hash
from testpulse.kb.rag.embedder import embedding_signature, get_embeddings

logger = structlog.get_logger(__name__)

_UPSERT_BATCH = 128


def point_id_for(node_id: str) -> str:
    """Deterministic Qdrant point ID for a graph / document node ID."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, node_id))


def _existing_state(client: QdrantClient, collection_name: str) -> tuple[int | None, dict[str, str]]:
    """Returns (vector_size, {point_id: content_hash}) for an existing collection."""
    info = client.get_collection(collection_name)
    vectors_cfg: Any = info.config.params.vectors
    size: int | None = None
    if isinstance(vectors_cfg, models.VectorParams):
        size = vectors_cfg.size

    hashes: dict[str, str] = {}
    offset: Any = None
    while True:
        records, offset = client.scroll(
            collection_name=collection_name,
            limit=256,
            offset=offset,
            with_payload=["content_hash"],
            with_vectors=False,
        )
        for r in records:
            payload = r.payload or {}
            hashes[str(r.id)] = str(payload.get("content_hash", ""))
        if offset is None:
            break
    return size, hashes


def _create_collection(client: QdrantClient, collection_name: str, dim: int) -> None:
    client.create_collection(
        collection_name=collection_name,
        vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE),
    )
    # Local mode ignores payload indexes (and warns); they matter on a Qdrant server.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=UserWarning)
        for field in ("node_id", "type"):
            try:
                client.create_payload_index(
                    collection_name=collection_name,
                    field_name=field,
                    field_schema=models.PayloadSchemaType.KEYWORD,
                )
            except Exception as exc:  # noqa: BLE001 — optional optimisation only
                logger.debug("indexer.payload_index_skipped", field=field, error=str(exc))


def index_chunks(
    chunks: list[dict[str, Any]],
    collection_name: str = "testpulse_codebase",
    client_path: str | Path | None = None,
    embedder_fn: Callable[[list[str]], list[list[float]]] | None = None,
    prune: bool = False,
) -> int:
    """
    Embeds and (incrementally) indexes chunks into a local Qdrant collection.

    Returns the number of chunks now present for this corpus (== len(chunks)).
    Set `prune=True` when `chunks` is the complete corpus for the collection so that
    points for deleted symbols/documents are removed.
    """
    target_path = Path(client_path or settings.qdrant_path)
    target_path.mkdir(parents=True, exist_ok=True)

    by_point: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        node_id = str(chunk["node_id"])
        pid = point_id_for(node_id)
        if pid in by_point:
            raise ValueError(f"Duplicate chunk node_id '{node_id}' — chunk IDs must be unique per collection.")
        by_point[pid] = chunk

    if not by_point and not prune:
        return 0

    # Hash = vector space signature + text: re-embed when either changes
    space = embedding_signature() if embedder_fn is None else "custom-embedder"

    def chunk_hash(text: str) -> str:
        return content_hash(space + "\n" + text)

    # --- Phase 1: read current index state (short-lived client) ---
    existing_dim: int | None = None
    existing_hashes: dict[str, str] = {}
    collection_present = False
    client = QdrantClient(path=str(target_path))
    try:
        if client.collection_exists(collection_name):
            collection_present = True
            existing_dim, existing_hashes = _existing_state(client, collection_name)
    finally:
        client.close()

    changed = [
        pid for pid, ch in by_point.items()
        if existing_hashes.get(pid) != chunk_hash(str(ch["text_content"]))
    ]
    stale = [pid for pid in existing_hashes if pid not in by_point] if prune else []

    # --- Phase 2: remote embedding (client closed) ---
    embed_func = embedder_fn or get_embeddings
    vectors: dict[str, list[float]] = {}
    if changed:
        embedded = embed_func([str(by_point[pid]["text_content"]) for pid in changed])
        if len(embedded) != len(changed):
            raise ValueError(f"Embedder returned {len(embedded)} vectors for {len(changed)} chunks.")
        vectors = dict(zip(changed, embedded, strict=True))

    new_dim = len(next(iter(vectors.values()))) if vectors else existing_dim
    rebuild = collection_present and existing_dim is not None and new_dim is not None and new_dim != existing_dim
    if rebuild:
        # Embedding model changed: every vector must be regenerated in the new space
        unchanged = [pid for pid in by_point if pid not in vectors]
        if unchanged:
            embedded = embed_func([str(by_point[pid]["text_content"]) for pid in unchanged])
            vectors.update(zip(unchanged, embedded, strict=True))
        logger.warning("indexer.rebuild_dimension_change", collection=collection_name,
                       old_dim=existing_dim, new_dim=new_dim)

    # --- Phase 3: write (short-lived client) ---
    client = QdrantClient(path=str(target_path))
    try:
        if rebuild:
            # Clear points BEFORE dropping the collection: in Qdrant local mode on Windows the
            # collection's storage file can survive delete_collection (file lock), and its old
            # points would be resurrected into the recreated collection with the old dimension.
            client.delete(collection_name, points_selector=models.FilterSelector(filter=models.Filter()))
            client.delete_collection(collection_name)
            collection_present = False
        if not collection_present and new_dim is not None:
            _create_collection(client, collection_name, new_dim)

        points = [
            models.PointStruct(
                id=pid,
                vector=vec,
                payload={
                    "node_id": str(by_point[pid]["node_id"]),
                    "text_content": str(by_point[pid]["text_content"]),
                    "content_hash": chunk_hash(str(by_point[pid]["text_content"])),
                    **by_point[pid].get("metadata", {}),
                },
            )
            for pid, vec in vectors.items()
        ]
        for i in range(0, len(points), _UPSERT_BATCH):
            client.upsert(collection_name=collection_name, points=points[i: i + _UPSERT_BATCH])

        if stale and not rebuild and client.collection_exists(collection_name):
            client.delete(
                collection_name=collection_name,
                points_selector=models.PointIdsList(points=list(stale)),
            )
    finally:
        client.close()

    logger.info(
        "indexer.synced",
        collection=collection_name,
        total=len(by_point),
        embedded=len(vectors),
        pruned=len(stale) if not rebuild else len(existing_hashes),
    )
    return len(by_point)
