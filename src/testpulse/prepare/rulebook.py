"""The Rule Book: documentation sections turned into rule cards linked to code (M2).

The rule reader sees a section and candidate functions as signature + docstring only, never a
body: the cards are later shown to the blind oracle, so they must come from the docs alone.
"""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError

from testpulse.config import Settings
from testpulse.kb.graph.queries import behavioural_predecessors, behavioural_successors
from testpulse.kb.knowledge_base import KnowledgeBase
from testpulse.kb.rag.chunker import chunk_document, discover_repo_documents
from testpulse.kb.tools import PlannerToolbox
from testpulse.llm.prompts import load_prompt, render
from testpulse.llm.router import LLMError, LLMRouter
from testpulse.models import RuleCard, RuleExample, RuleLink

logger = structlog.get_logger(__name__)

_MIN_SECTION_CHARS = 80
_QUERY_CHARS = 1500
_SEARCH_TOP_K = 8
_SEARCH_POOL = 40  # module and route chunks share the index, so look further than top_k
_PARALLEL_CALLS = 4
_SETUP_HEADING = re.compile(r"\b(install\w*|set[ -]?up|setting up|running|develop\w*)\b", re.IGNORECASE)


@dataclass
class DocSection:
    section_hash: str  # sha256 of the normalised text
    location: str  # file + heading breadcrumb
    text: str


class RuleExampleDraft(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True)
    input: str
    output: str


class RuleLinkDraft(BaseModel):
    node_id: str
    confidence: float  # clamped to 0..1 afterwards


class RuleCardDraft(BaseModel):
    quote: str
    statement: str
    examples: list[RuleExampleDraft] = []
    layer: Literal["service", "api", "db"]
    links: list[RuleLinkDraft] = []


class RuleReaderOut(BaseModel):
    rules: list[RuleCardDraft]


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _plain(text: str) -> str:
    """Text as a reader sees it: markdown emphasis, list markers and spacing do not count."""
    text = re.sub(r"(?m)^\s*(?:[-+*]|\d+[.)])\s+", "", text)
    return _normalise(re.sub(r"[*_`]|~~", "", text))


def _quoted(quote: str, source: str) -> bool:
    """
    Verbatim from the section: in one piece, or line by line (a model quoting one list item
    repeats the sentence that introduces the list and skips the items in between).
    """
    lines = [p for p in map(_plain, quote.splitlines()) if p]
    return bool(lines) and (_plain(quote) in source or all(line in source for line in lines))


# digit groups of three after a comma, underscore or (thin, no-break) space belong to one
# number: "1,007", "1_007" and "1 007" are all 1007
_NUMBER = re.compile(r"\d+(?:[,_ \u00a0\u202f]\d{3})*(?:\.\d+)?")
_GROUP_SEPARATORS = str.maketrans("", "", ",_ \u00a0\u202f")


def numbers_in(text: str) -> set[float]:
    """The numbers written in a text, however their digits are grouped."""
    found = set()
    for token in _NUMBER.findall(text):
        try:
            found.add(float(token.translate(_GROUP_SEPARATORS)))
        except ValueError:
            continue
    return found


def documented_examples(examples: list[RuleExample], section_text: str) -> list[RuleExample]:
    """The examples the section really gives. The rule reader is asked to copy them, but only
    the quote was checked; an invented example would make a guess look documented. A side of
    an example counts as found when its text is in the section, or when every number it
    holds is written there."""
    source = _plain(section_text).lower()
    numbers = numbers_in(section_text)

    def found(part: str) -> bool:
        plain = _plain(part).lower()
        if not plain:
            return False
        held = numbers_in(part)
        return plain in source or (bool(held) and held <= numbers)

    kept = [e for e in examples if found(e.input) and found(e.output)]
    if len(kept) < len(examples):
        logger.warning("rulebook.example_not_found", dropped=len(examples) - len(kept))
    return kept


def doc_sections(kb: KnowledgeBase, snapshot_dir: Path) -> list[DocSection]:
    """One entry per documentation heading section of the snapshot."""
    root = Path(snapshot_dir).resolve()
    sections: dict[str, DocSection] = {}
    for path in discover_repo_documents(root):
        rel = path.relative_to(root).as_posix()
        for chunk in chunk_document(path, rel):
            breadcrumb = chunk["metadata"]["section_path"]
            titles = breadcrumb.split(" > ")
            # the first heading of a README is the project's name, not a section title
            if path.stem.lower() == "readme" and any(
                    _SETUP_HEADING.search(t) for t in (titles[1:] or titles)):
                continue
            # the chunk starts with a TestPulse header block that ends at the first blank line
            text = chunk["text_content"].split("\n\n", 1)[1].strip()
            if len(text) < _MIN_SECTION_CHARS:
                continue
            digest = hashlib.sha256(_normalise(text).encode("utf-8")).hexdigest()
            sections.setdefault(digest, DocSection(digest, f"{rel} > {breadcrumb}", text))
    logger.info("rulebook.sections", workspace_id=kb.workspace_id, sections=len(sections))
    return list(sections.values())


def _candidates(kb: KnowledgeBase, toolbox: PlannerToolbox, section: DocSection) -> list[str]:
    """
    Functions the section may be about: the closest search hits with their direct callers and
    callees, every route handler, and what each handler calls. Search alone misses the code
    that applies a rule without using its words.
    """
    graph = kb.graph

    def usable(node_id: str) -> bool:
        attrs = graph.nodes.get(node_id)
        return bool(attrs) and attrs.get("node_type") != "file" and not attrs.get("is_test")

    routes = sorted(n for n, a in graph.nodes(data=True) if a.get("is_entry_point") and usable(n))
    ranked = toolbox.search_code_ids(section.text[:_QUERY_CHARS], top_k=_SEARCH_POOL)
    hits = [n for n in ranked if usable(n) and n not in routes][:_SEARCH_TOP_K]
    near = [m for n in hits
            for m in (*behavioural_successors(graph, n), *behavioural_predecessors(graph, n))]
    called = [m for n in routes for m in behavioural_successors(graph, n)]
    return [n for n in dict.fromkeys([*hits, *sorted(near), *routes, *sorted(called)])
            if usable(n)]


def _candidate_line(kb: KnowledgeBase, node_id: str) -> str:
    attrs = kb.graph.nodes[node_id]
    parts = [node_id]
    if attrs.get("is_entry_point"):
        route = attrs.get("full_route_path") or attrs.get("route_path")
        parts.append(f"{attrs.get('http_method')} {route}")
    parts.append(_normalise(str(attrs.get("signature") or attrs.get("label"))))
    docstring = str(attrs.get("docstring") or "").strip()
    if docstring:
        parts.append(_normalise("\n".join(docstring.splitlines()[:3])))
    return " | ".join(parts)


def _messages(section: DocSection, candidate_lines: list[str]) -> list[dict]:
    user = (f"SECTION LOCATION: {section.location}\n\nSECTION TEXT:\n{section.text}\n\n"
            "CANDIDATES:\n" + "\n".join(candidate_lines))
    return [{"role": "system", "content": render("rule_reader")}, {"role": "user", "content": user}]


def _to_cards(out: RuleReaderOut, section: DocSection, candidates: list[str]) -> list[RuleCard]:
    source = _plain(section.text)
    cards: list[RuleCard] = []
    for draft in out.rules:
        if not _quoted(draft.quote, source):
            logger.warning("rulebook.quote_not_found", location=section.location,
                           quote=draft.quote[:200])
            continue
        links: dict[str, float] = {}
        for link in draft.links:
            if link.node_id in candidates:
                confidence = min(1.0, max(0.0, link.confidence))
                links[link.node_id] = max(confidence, links.get(link.node_id, 0.0))
        cards.append(RuleCard(
            rule_id=f"R-{section.section_hash[:6]}-{len(cards) + 1}",
            quote=draft.quote.strip(),
            statement=draft.statement.strip(),
            examples=[RuleExample(input=e.input, output=e.output) for e in draft.examples],
            layer=draft.layer,
            links=[RuleLink(node_id=n, confidence=c) for n, c in links.items()],
            doc_location=section.location,
            section_hash=section.section_hash,
        ))
    return cards


def _cache_path(workspace_id: str, settings: Settings) -> Path:
    return settings.workspace_dir / "rulebook" / workspace_id / "cards.json"


def _read_cache(path: Path) -> dict[str, list[RuleCard]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {h: [RuleCard.model_validate(c) for c in cards] for h, cards in data.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError, ValidationError) as exc:
        logger.warning("rulebook.cache_unreadable", path=str(path), error=str(exc)[:200])
        return {}


def build_rulebook(kb: KnowledgeBase, snapshot_dir: Path, router: LLMRouter,
                   settings: Settings) -> list[RuleCard]:
    """Rule cards for the current docs; only sections not seen before cost an LLM call."""
    path = _cache_path(kb.workspace_id, settings)
    # cards read with an older prompt are read again
    version_path = path.with_name("prompt_hash.txt")
    version = hashlib.sha256(load_prompt("rule_reader").encode("utf-8")).hexdigest()
    current_prompt = version_path.exists() and version_path.read_text(encoding="utf-8") == version
    cached = _read_cache(path) if current_prompt else {}
    sections = doc_sections(kb, snapshot_dir)
    new = [s for s in sections if s.section_hash not in cached]

    # Local Qdrant cannot be opened twice at once: search one section at a time, then fan out.
    toolbox = PlannerToolbox.from_knowledge_base(kb)
    candidates = {s.section_hash: _candidates(kb, toolbox, s) for s in new}

    def read(section: DocSection) -> list[RuleCard] | LLMError:
        ids = candidates[section.section_hash]
        messages = _messages(section, [_candidate_line(kb, n) for n in ids])
        try:
            out = router.complete_structured("rule_reader", messages, RuleReaderOut)
        except LLMError as exc:  # left out of the cache, so the next run tries it again
            logger.warning("rulebook.section_failed", location=section.location,
                           error=str(exc)[:300])
            return exc
        return _to_cards(out, section, ids)

    if new:
        with ThreadPoolExecutor(max_workers=_PARALLEL_CALLS) as pool:
            results = list(pool.map(read, new))
        failures = [r for r in results if isinstance(r, LLMError)]
        if len(failures) == len(new):
            raise failures[0]
        for section, result in zip(new, results, strict=True):
            if not isinstance(result, LLMError):
                cached[section.section_hash] = result

    current = {s.section_hash: [c.model_copy(update={
        "doc_location": s.location, "examples": documented_examples(c.examples, s.text)})
                                for c in cached[s.section_hash]]
               for s in sections if s.section_hash in cached}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({h: [c.model_dump(mode="json") for c in cards]
                                for h, cards in current.items()}, indent=2), encoding="utf-8")
    temp.replace(path)
    version_path.write_text(version, encoding="utf-8")
    return [card for cards in current.values() for card in cards]


def load_rulebook(workspace_id: str, settings: Settings) -> list[RuleCard]:
    """The cards saved by the last build."""
    return [c for cards in _read_cache(_cache_path(workspace_id, settings)).values() for c in cards]


# Which linked functions a rule is checked against (M2 review). The rule reader links broadly,
# which turned ShopLite's 120 cards into 391 rule checks, many on functions that only pass a
# value along. A link owns its card when it is within OWNER_WINDOW of the card's strongest
# link; a card that would still have more than MAX_RULE_OWNERS owners is a cross-cutting
# convention ("every amount is in cents") and is owned by its strongest link only.
OWNER_WINDOW = 0.3
MAX_RULE_OWNERS = 4


def rule_owners(card: RuleCard, min_conf: float = 0.5) -> list[str]:
    """The node ids a card is checked against (see the note above); first listed wins a tie."""
    links = [ln for ln in card.links if ln.confidence >= min_conf]
    if not links:
        return []
    strongest = max(links, key=lambda ln: ln.confidence)
    floor = strongest.confidence - OWNER_WINDOW - 1e-9
    owners = list(dict.fromkeys(ln.node_id for ln in links if ln.confidence >= floor))
    return owners if len(owners) <= MAX_RULE_OWNERS else [strongest.node_id]


def cards_for(node_id: str, cards: list[RuleCard], min_conf: float = 0.5) -> list[RuleCard]:
    """Cards that `node_id` owns (see `rule_owners`)."""
    return [c for c in cards if node_id in rule_owners(c, min_conf)]
