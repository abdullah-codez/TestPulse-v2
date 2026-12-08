"""
TestPulse — Dual-Strategy Repository Chunker

1. Code-Aware RAG chunks (one chunk per knowledge-graph node, keyed by the node ID):
   - function / method: exact source span + cAST header (signature, route, callers, callees)
   - class: a *skeleton* (class header, docstring, class attributes, method signatures with
     bodies elided) — the full method bodies live in their own chunks
   - module: module-level context (imports, router declarations, globals) with top-level
     function/class bodies elided — keyed by the file node ID

2. Document RAG chunks (business / implementation documentation):
   - Markdown split by headings (fenced-code aware) with a heading breadcrumb
   - Plain text / reStructuredText split by paragraphs
   - Optional PDF text extraction when `pypdf` is installed
   - Oversized sections are split on paragraph boundaries; every chunk ID is unique
   - Documents can live inside the repo OR be supplied externally (business specs
     received alongside the repo); external docs are tagged `origin="external"`.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import networkx as nx

from testpulse.config import settings
from testpulse.kb.graph.ast_extractor import DEFAULT_IGNORE_DIRS, DEFAULT_IGNORE_FILES

CODE_CHUNK_HEADER = "# [TestPulse cAST Chunk]"
DOC_CHUNK_HEADER = "# [TestPulse Descriptive Chunk]"

DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".rst", ".txt", ".pdf"})
_NON_DOC_TXT = re.compile(r"^(requirements.*|constraints.*|.*\.lock|license|licence|notice)(\.txt)?$", re.IGNORECASE)
_MODULE_CHUNK_MAX_LINES = 200


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def content_hash(text: str) -> str:
    """Stable content fingerprint used for incremental re-indexing."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_lines(file_path: Path, file_cache: dict[Path, list[str]]) -> list[str]:
    if file_path not in file_cache:
        try:
            file_cache[file_path] = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            file_cache[file_path] = []
    return file_cache[file_path]


def _extract_source_lines(
    file_path: Path,
    line_start: int,
    line_end: int,
    file_cache: dict[Path, list[str]],
) -> str:
    """Reads 1-indexed line range [line_start, line_end] inclusive from file_path."""
    lines = _read_lines(file_path, file_cache)
    start_idx = max(0, line_start - 1)
    end_idx = min(len(lines), line_end)
    return "\n".join(lines[start_idx:end_idx])


def _edge_relations(data: dict[str, Any]) -> set[str]:
    rels = data.get("relations")
    if isinstance(rels, list) and rels:
        return {str(r) for r in rels}
    return {str(data.get("relation", ""))}


def _get_callers_for_node(G: nx.DiGraph, node_id: str) -> list[str]:
    """Direct behavioural callers (calls / depends_on) of node_id, as labels."""
    callers: set[str] = set()
    for pred in G.predecessors(node_id):
        if _edge_relations(G.edges[pred, node_id]) & {"calls", "depends_on"}:
            callers.add(str(G.nodes[pred].get("label", pred)))
    return sorted(callers)


def _get_callees_for_node(G: nx.DiGraph, node_id: str) -> list[str]:
    """Direct behavioural callees of node_id, as qualified names."""
    callees: set[str] = set()
    for succ in G.successors(node_id):
        if _edge_relations(G.edges[node_id, succ]) & {"calls", "depends_on"}:
            attrs = G.nodes[succ]
            callees.add(str(attrs.get("qualified_name") or attrs.get("label", succ)))
    return sorted(callees)


def _contained_children(G: nx.DiGraph, node_id: str) -> list[str]:
    return [
        c for c in G.successors(node_id)
        if "contains" in _edge_relations(G.edges[node_id, c])
    ]


def _elide_spans(
    lines: list[str],
    first_line: int,
    spans: list[tuple[int, int, int]],
) -> list[str]:
    """
    Returns `lines` (whose first element is source line `first_line`) with each
    (start, end, signature_line_count) span collapsed to its signature plus `...`.
    """
    out: list[str] = []
    spans_by_start = {s: (e, sig) for s, e, sig in spans}
    line_no = first_line
    idx = 0
    while idx < len(lines):
        if line_no in spans_by_start:
            end, sig_lines = spans_by_start[line_no]
            sig_block = lines[idx: idx + max(1, sig_lines)]
            out.extend(sig_block)
            first = sig_block[0] if sig_block else ""
            indent = first[: len(first) - len(first.lstrip())]
            out.append(f"{indent}    ...")
            skip = end - line_no + 1
            idx += skip
            line_no += skip
            continue
        out.append(lines[idx])
        idx += 1
        line_no += 1
    return out


def _signature_line_count(attrs: dict[str, Any]) -> int:
    sig = str(attrs.get("signature") or "")
    return sig.count("\n") + 1 if sig else 1


# ---------------------------------------------------------------------------
# Strategy 1: Code-aware chunks
# ---------------------------------------------------------------------------

def _code_header(
    node_id: str,
    attrs: dict[str, Any],
    line_start: int,
    line_end: int,
    callers: list[str],
    callees: list[str],
    kind: str,
) -> str:
    rel_source = Path(str(attrs.get("source_file", ""))).as_posix()
    lines = [
        CODE_CHUNK_HEADER,
        f"# Node ID: {node_id}",
        f"# File: {rel_source} (L{line_start}-L{line_end})",
        f"# Kind: {kind}",
    ]
    qualified = attrs.get("qualified_name")
    module = attrs.get("module_path")
    if qualified and module:
        lines.append(f"# Import: from {module} import {str(qualified).split('.')[0]}")
    if attrs.get("is_entry_point"):
        route = attrs.get("full_route_path") or attrs.get("route_path")
        lines.append(f"# Route: {attrs.get('http_method', 'GET')} {route}")
    if attrs.get("is_test"):
        lines.append("# Client test code (read-only behavioural evidence)")
    lines.append(f"# Callers: {', '.join(callers) if callers else 'None'}")
    lines.append(f"# Callees: {', '.join(callees) if callees else 'None'}")
    return "\n".join(lines) + "\n\n"


def chunk_code(G: nx.DiGraph, workspace_path: Path) -> list[dict[str, Any]]:
    """
    Builds code-aware RAG chunks: one per function/method/class node (keyed by node ID)
    plus one module-context chunk per Python file (keyed by the file node ID).
    """
    workspace_path = Path(workspace_path).resolve()
    chunks: list[dict[str, Any]] = []
    file_cache: dict[Path, list[str]] = {}

    for node_id, attrs in G.nodes(data=True):
        node_type = str(attrs.get("node_type", ""))
        source_file = attrs.get("source_file")
        try:
            line_start = int(attrs.get("line_start") or 0)
            line_end = int(attrs.get("line_end") or 0)
        except (TypeError, ValueError):
            continue
        if not source_file or line_start <= 0 or line_end < line_start:
            continue

        file_path = workspace_path / str(source_file)
        lines = _read_lines(file_path, file_cache)[line_start - 1: line_end]
        if not any(ln.strip() for ln in lines):
            continue

        if node_type == "file":
            if attrs.get("language") != "python":
                continue
            spans = []
            for child in _contained_children(G, str(node_id)):
                c_attrs = G.nodes[child]
                spans.append((int(c_attrs["line_start"]), int(c_attrs["line_end"]), _signature_line_count(c_attrs)))
            body_lines = _elide_spans(lines, line_start, spans)[:_MODULE_CHUNK_MAX_LINES]
            kind = "module"
            callers: list[str] = []
            callees: list[str] = []
        elif node_type == "class":
            spans = []
            for child in _contained_children(G, str(node_id)):
                c_attrs = G.nodes[child]
                if c_attrs.get("node_type") in ("method", "function"):
                    spans.append((int(c_attrs["line_start"]), int(c_attrs["line_end"]), _signature_line_count(c_attrs)))
            body_lines = _elide_spans(lines, line_start, spans)
            kind = "class (skeleton: method bodies are separate chunks)"
            callers = _get_callers_for_node(G, str(node_id))
            callees = []
        elif node_type in ("function", "method"):
            body_lines = lines
            kind = node_type
            callers = _get_callers_for_node(G, str(node_id))
            callees = _get_callees_for_node(G, str(node_id))
        else:
            continue

        snippet = "\n".join(body_lines)
        text = _code_header(str(node_id), attrs, line_start, line_end, callers, callees, kind) + snippet
        chunks.append({
            "node_id": str(node_id),
            "text_content": text,
            "metadata": {
                "type": "code",
                "node_id": str(node_id),
                "symbol": str(attrs.get("label", "")),
                "qualified_name": str(attrs.get("qualified_name", "")),
                "node_type": "module" if node_type == "file" else node_type,
                "source_file": Path(str(source_file)).as_posix(),
                "line_start": line_start,
                "line_end": line_end,
                "callers": callers,
                "cyclomatic_complexity": attrs.get("cyclomatic_complexity", 1),
                "is_entry_point": bool(attrs.get("is_entry_point", False)),
                "is_test": bool(attrs.get("is_test", False)),
                "ast_hash": attrs.get("ast_hash"),
            },
        })

    return chunks


# ---------------------------------------------------------------------------
# Strategy 2: Document RAG chunks
# ---------------------------------------------------------------------------

def _slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]+", "-", text.lower()).strip("-") or "section"


def _split_oversized(text: str, max_chars: int) -> list[str]:
    """Splits text on blank-line paragraph boundaries into pieces of at most ~max_chars."""
    if len(text) <= max_chars:
        return [text]
    paragraphs = re.split(r"\n\s*\n", text)
    pieces: list[str] = []
    current = ""
    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars or not current:
            current = candidate
        else:
            pieces.append(current)
            current = para
    if current:
        pieces.append(current)
    # Hard-wrap any single paragraph that is still too long
    final: list[str] = []
    for piece in pieces:
        while len(piece) > max_chars:
            cut = piece.rfind("\n", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            final.append(piece[:cut])
            piece = piece[cut:].lstrip("\n")
        if piece.strip():
            final.append(piece)
    return final


def _make_doc_chunks(
    sections: list[tuple[list[str], str]],
    rel_label: str,
    doc_kind: str,
    origin: str,
    max_chars: int,
) -> list[dict[str, Any]]:
    """sections: [(heading_path, text)] -> chunk dicts with unique node IDs."""
    chunks: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for heading_path, sec_text in sections:
        sec_text = sec_text.strip()
        if not sec_text:
            continue
        title = heading_path[-1] if heading_path else "Overview"
        base_id = f"doc::{rel_label}#{_slugify(title)}"
        pieces = _split_oversized(sec_text, max_chars)
        for part_idx, piece in enumerate(pieces):
            node_id = base_id if part_idx == 0 else f"{base_id}~{part_idx + 1}"
            dup = 2
            while node_id in used_ids:
                node_id = f"{base_id}-{dup}" if part_idx == 0 else f"{base_id}-{dup}~{part_idx + 1}"
                dup += 1
            used_ids.add(node_id)

            breadcrumb = " > ".join(heading_path) if heading_path else title
            header = (
                f"{DOC_CHUNK_HEADER}\n"
                f"# Node ID: {node_id}\n"
                f"# File: {rel_label}\n"
                f"# Section: {title}\n"
                f"# Path: {breadcrumb}\n\n"
            )
            chunks.append({
                "node_id": node_id,
                "text_content": header + piece,
                "metadata": {
                    "type": "text",
                    "node_id": node_id,
                    "source_file": rel_label,
                    "section": title,
                    "section_path": breadcrumb,
                    "doc_kind": doc_kind,
                    "origin": origin,
                    "part": part_idx + 1,
                },
            })
    return chunks


def chunk_markdown_file(
    file_path: Path,
    rel_path: str,
    origin: str = "repo",
    max_chars: int | None = None,
) -> list[dict[str, Any]]:
    """
    Semantically splits a Markdown file into sections based on ATX headings,
    ignoring '#' lines inside fenced code blocks. Each chunk carries a heading breadcrumb.
    """
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    sections: list[tuple[list[str], str]] = []
    heading_stack: list[tuple[int, str]] = []
    current_path: list[str] = []
    current_lines: list[str] = []
    in_fence = False
    fence_marker = ""

    def flush() -> None:
        # A heading with no body of its own ("## Pricing" directly followed by "### Shipping")
        # carries no rule; emitting it would let a near-empty chunk win semantic search and
        # crowd real rules out of the top-k. Its title still reaches the children through the
        # breadcrumb path.
        body = current_lines[1:] if current_lines and re.match(r"^#{1,6}\s", current_lines[0]) else current_lines
        if any(ln.strip() for ln in body):
            sections.append((list(current_path) or ["Overview"], "\n".join(current_lines)))

    for line in content.splitlines():
        stripped = line.lstrip()
        fence = re.match(r"^(```+|~~~+)", stripped)
        if fence:
            marker = fence.group(1)[:3]
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            current_lines.append(line)
            continue

        heading = None if in_fence else re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
        if heading:
            flush()
            current_lines = [line]
            level = len(heading.group(1))
            title = heading.group(2).strip() or "Section"
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            current_path = [t for _, t in heading_stack]
        else:
            current_lines.append(line)
    flush()

    return _make_doc_chunks(sections, rel_path, "markdown", origin, max_chars or settings.rag_doc_chunk_chars)


def chunk_text_file(
    file_path: Path,
    rel_path: str,
    origin: str = "repo",
    max_chars: int | None = None,
) -> list[dict[str, Any]]:
    """Chunks plain text / reStructuredText by paragraphs into size-capped windows."""
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    kind = "rst" if file_path.suffix.lower() == ".rst" else "text"
    return _make_doc_chunks([([file_path.stem], content)], rel_path, kind, origin, max_chars or settings.rag_doc_chunk_chars)


def chunk_pdf_file(
    file_path: Path,
    rel_path: str,
    origin: str = "repo",
    max_chars: int | None = None,
) -> list[dict[str, Any]]:
    """Extracts text from a PDF (one section per page) when `pypdf` is available."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError:
        return []
    try:
        reader = PdfReader(str(file_path))
        sections = [
            ([f"Page {i + 1}"], page.extract_text() or "")
            for i, page in enumerate(reader.pages)
        ]
    except Exception:  # noqa: BLE001 — corrupt/encrypted PDFs are skipped, not fatal
        return []
    return _make_doc_chunks(sections, rel_path, "pdf", origin, max_chars or settings.rag_doc_chunk_chars)


def chunk_document(file_path: Path, rel_label: str, origin: str = "repo") -> list[dict[str, Any]]:
    """Dispatches a single document to the right chunker by extension."""
    suffix = file_path.suffix.lower()
    if suffix in (".md", ".markdown"):
        return chunk_markdown_file(file_path, rel_label, origin=origin)
    if suffix in (".txt", ".rst"):
        return chunk_text_file(file_path, rel_label, origin=origin)
    if suffix == ".pdf":
        return chunk_pdf_file(file_path, rel_label, origin=origin)
    return []


def discover_repo_documents(workspace_path: Path) -> list[Path]:
    """Finds documentation files inside the client repo (skipping vendored/hidden dirs)."""
    workspace_path = Path(workspace_path).resolve()
    found: list[Path] = []
    for root, dirs, files in os.walk(workspace_path):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
        for file_name in files:
            if file_name in DEFAULT_IGNORE_FILES or file_name.startswith("."):
                continue
            path = Path(root) / file_name
            if path.suffix.lower() not in DOC_EXTENSIONS:
                continue
            if path.suffix.lower() == ".txt" and _NON_DOC_TXT.match(file_name):
                continue
            found.append(path)
    return sorted(found)


def _expand_external(paths: Iterable[Path | str]) -> list[Path]:
    expanded: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser().resolve()
        if p.is_dir():
            expanded.extend(sorted(q for q in p.rglob("*") if q.is_file() and q.suffix.lower() in DOC_EXTENSIONS))
        elif p.is_file() and p.suffix.lower() in DOC_EXTENSIONS:
            expanded.append(p)
    return expanded


def chunk_documents(
    workspace_path: Path,
    extra_doc_paths: Iterable[Path | str] = (),
) -> list[dict[str, Any]]:
    """
    Document RAG corpus: repo documentation + externally supplied business/implementation docs.
    External docs are labelled 'external/<file name>' so they never collide with repo paths.
    """
    workspace_path = Path(workspace_path).resolve()
    chunks: list[dict[str, Any]] = []
    for path in discover_repo_documents(workspace_path):
        rel = path.relative_to(workspace_path).as_posix()
        chunks.extend(chunk_document(path, rel, origin="repo"))

    used_labels: set[str] = set()
    for path in _expand_external(extra_doc_paths):
        label = f"external/{path.name}"
        n = 2
        while label in used_labels:
            label = f"external/{path.stem}-{n}{path.suffix}"
            n += 1
        used_labels.add(label)
        chunks.extend(chunk_document(path, label, origin="external"))
    return chunks


# ---------------------------------------------------------------------------
# Combined (backward compatible) entry point
# ---------------------------------------------------------------------------

def chunk_repository(G: nx.DiGraph, workspace_path: Path) -> list[dict[str, Any]]:
    """
    Dual-strategy repository chunker returning code chunks followed by repo document chunks.
    Each chunk: {"node_id": ..., "text_content": ..., "metadata": {"type": "code"|"text", ...}}.
    """
    return chunk_code(G, workspace_path) + chunk_documents(workspace_path)
