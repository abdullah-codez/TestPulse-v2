"""
TestPulse — Jina AI Embedder
Produces dense vector embeddings through the Jina AI Embeddings API
(https://api.jina.ai/v1/embeddings). Remote only: no ML runtime is loaded into the
TestPulse process.

Jina models are task-aware: indexed chunks are embedded with the passage adapter
(TESTPULSE_EMBEDDING_DOCUMENT_TASK, default "retrieval.passage") and retrieval inputs with
the query adapter (TESTPULSE_EMBEDDING_QUERY_TASK, default "retrieval.query").

Transient failures (429, 5xx, timeouts, network) are retried with exponential backoff;
credential / request errors (other 4xx) are raised immediately.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any, Literal

import httpx
import structlog

from testpulse.config import settings

logger = structlog.get_logger(__name__)

InputType = Literal["document", "query"]

JINA_EMBEDDINGS_URL = "https://api.jina.ai/v1/embeddings"
# Accepted for readability in .env ("jina_ai/jina-embeddings-v5-omni-small"); stripped on the wire
JINA_PREFIX = "jina_ai/"
_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class EmbeddingRequestError(RuntimeError):
    """Non-transient embedding failure (bad key, unknown model, invalid parameter)."""


class _TransientEmbeddingError(RuntimeError):
    """Retryable embedding failure (rate limit, server error, network)."""


def _model_id(model: str) -> str:
    return model.strip().removeprefix(JINA_PREFIX)


def _task_for(input_type: InputType) -> str:
    return settings.embedding_query_task if input_type == "query" else settings.embedding_document_task


def _resolve_api_key(explicit: str | None) -> str:
    return explicit or settings.embedding_api_key or os.environ.get("JINA_API_KEY", "")


def _embed_batch(texts: list[str], model: str, api_key: str, task: str) -> list[list[float]]:
    if not api_key:
        raise EmbeddingRequestError(
            "Jina embeddings need an API key: set TESTPULSE_EMBEDDING_API_KEY (or JINA_API_KEY) in .env"
        )
    payload: dict[str, Any] = {"model": _model_id(model), "input": texts}
    if task:
        payload["task"] = task
    if settings.embedding_dimensions:
        payload["dimensions"] = settings.embedding_dimensions
    try:
        response = httpx.post(
            JINA_EMBEDDINGS_URL,
            json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=settings.llm_timeout_seconds,
        )
    except httpx.HTTPError as exc:  # network / timeout
        raise _TransientEmbeddingError(f"Jina request failed: {exc}") from exc

    if response.status_code in _TRANSIENT_STATUS:
        raise _TransientEmbeddingError(f"Jina HTTP {response.status_code}: {response.text[:300]}")
    if response.status_code >= 400:
        raise EmbeddingRequestError(f"Jina HTTP {response.status_code}: {response.text[:500]}")

    data = response.json().get("data", [])
    # Items carry an `index`; keep request order regardless of response order
    ordered = sorted(data, key=lambda item: item.get("index", 0))
    return [list(item["embedding"]) for item in ordered]


def _with_retry(call: Callable[[], list[list[float]]], model: str, max_attempts: int, backoff_base: float) -> list[list[float]]:
    last_error: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return call()
        except EmbeddingRequestError:
            # Not transient: a wrong key/model/parameter fails identically on every retry
            raise
        except _TransientEmbeddingError as exc:
            last_error = exc
            if attempt < max_attempts - 1:
                wait = backoff_base * (2 ** attempt)
                logger.warning("embedder.retry", model=model, attempt=attempt + 1,
                               wait_seconds=wait, error=str(exc)[:300])
                if wait > 0:
                    time.sleep(wait)
    assert last_error is not None
    raise last_error


def embedding_signature(model: str | None = None) -> str:
    """
    Identifies the vector space chunks are embedded into (model + passage task + dims).
    Stored with every point so a change forces re-embedding even when the vector
    dimension happens to stay the same.
    """
    target = _model_id(model or settings.embedding_model)
    return f"{target}|{settings.embedding_document_task}|{settings.embedding_dimensions or ''}"


def get_embeddings(
    texts: list[str],
    model: str | None = None,
    api_key: str | None = None,
    batch_size: int | None = None,
    max_attempts: int | None = None,
    backoff_base: float | None = None,
    input_type: InputType = "document",
) -> list[list[float]]:
    """
    Embeds a list of texts, split into sub-batches of settings.embedding_batch_size.
    `input_type` selects the task adapter ("document" for indexing, "query" for retrieval).
    """
    if not texts:
        return []

    target_model = model or settings.embedding_model
    target_api_key = _resolve_api_key(api_key)
    target_batch_size = max(1, batch_size or settings.embedding_batch_size or 32)
    attempts = max(1, max_attempts or settings.llm_max_retries)
    backoff = settings.llm_backoff_base_seconds if backoff_base is None else backoff_base
    task = _task_for(input_type)

    all_embeddings: list[list[float]] = []
    for i in range(0, len(texts), target_batch_size):
        batch = texts[i : i + target_batch_size]

        def call(batch: list[str] = batch) -> list[list[float]]:
            return _embed_batch(batch, target_model, target_api_key, task)

        try:
            batch_vectors = _with_retry(call, target_model, attempts, backoff)
        except Exception as exc:
            logger.error("embedder.failed", model=target_model, error=str(exc)[:500])
            raise RuntimeError(f"Failed to generate embeddings via model '{target_model}': {exc}") from exc

        if len(batch_vectors) != len(batch):
            raise RuntimeError(
                f"Embedding endpoint returned {len(batch_vectors)} vectors for a batch of {len(batch)} texts."
            )
        all_embeddings.extend(batch_vectors)

    return all_embeddings


def get_embedding(
    text: str,
    model: str | None = None,
    api_key: str | None = None,
    input_type: InputType = "query",
) -> list[float]:
    """Embeds a single text (a retrieval query by default)."""
    vectors = get_embeddings(texts=[text], model=model, api_key=api_key, input_type=input_type)
    if not vectors:
        raise ValueError("Embedding endpoint returned empty vector list.")
    return vectors[0]
