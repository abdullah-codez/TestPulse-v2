from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_tools import _bow_embed

from testpulse.__main__ import _say
from testpulse.config import settings
from testpulse.kb.tools import PlannerToolbox
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import LLMError, LLMRouter
from testpulse.prepare.rulebook import (
    _plain,
    _quoted,
    build_rulebook,
    cards_for,
    doc_sections,
    load_rulebook,
)
from testpulse.prepare.snapshot import create_snapshot, sync_knowledge_base

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"
ORDER_TOTAL = "app/logic.py::order_total"


def embed(texts: list[str]) -> list[list[float]]:
    return [_bow_embed(t) for t in texts]


def rule_reply(request: dict) -> str:
    """One good card and one invented quote per section, whatever order the calls arrive in."""
    asked = request["messages"][1]["content"]
    quantity = "Order quantity" in asked.splitlines()[0]
    good = {
        "quote": "at most 10 units. Ordering more is rejected." if quantity
        else "The line total is the unit price times the quantity.",
        "statement": "At most 10 units." if quantity else "Total is price times quantity.",
        "examples": [] if quantity else [{"input": "250 x 4", "output": 1000}],
        "layer": "service",
        "links": [{"node_id": ORDER_TOTAL, "confidence": 1.7},
                  {"node_id": "app/nowhere.py::ghost", "confidence": 0.9}],
    }
    invented = {"quote": "Orders over 100 are free.", "statement": "x", "layer": "service"}
    return json.dumps({"rules": [invented, good]})


@pytest.fixture
def prepared(tmp_path: Path):
    snapshot = create_snapshot(MINI_APP, tmp_path / "snapshot")
    kb = sync_knowledge_base(MINI_APP, settings, embedder_fn=embed, query_embedder_fn=_bow_embed)
    return kb, snapshot


def _build(prepared, fake: FakeLLM):
    kb, snapshot = prepared
    return build_rulebook(kb, snapshot, LLMRouter(settings, completion_fn=fake), settings)


def test_cards_are_verified_linked_and_cached(prepared) -> None:
    fake = FakeLLM({"rule_reader": rule_reply})
    cards = _build(prepared, fake)
    assert len(fake.calls) == 2 and len(cards) == 2  # invented quotes dropped
    for card in cards:
        assert [(ln.node_id, ln.confidence) for ln in card.links] == [(ORDER_TOTAL, 1.0)]
        assert card.rule_id == f"R-{card.section_hash[:6]}-1"
        assert card.doc_location.startswith("docs/rules.md > Business rules > ")
    assert [e.output for c in cards for e in c.examples] == ["1000"]
    assert cards_for(ORDER_TOTAL, cards) == cards and cards_for("other", cards) == []

    again = _build(prepared, fake)
    assert len(fake.calls) == 2 and again == cards
    assert load_rulebook(prepared[0].workspace_id, settings) == cards


def test_the_rule_reader_never_sees_function_bodies(prepared) -> None:
    fake = FakeLLM({"rule_reader": rule_reply})
    _build(prepared, fake)
    sent = " ".join(m["content"] for call in fake.calls for m in call["messages"])
    assert "def order_total(price_cents: int, quantity: int) -> int:" in sent
    assert "Total price of an order line in cents." in sent
    assert "GET /items/{item_id}" in sent
    for body_line in ("return price_cents * quantity", "MAX_QUANTITY", "db.get(Item"):
        assert body_line not in sent


def test_a_failed_section_is_retried_next_time(prepared) -> None:
    def flaky(request: dict):
        if "Line total" in request["messages"][1]["content"].splitlines()[0]:
            return "not json"
        return rule_reply(request)

    assert len(_build(prepared, FakeLLM({"rule_reader": flaky}))) == 1
    retry = FakeLLM({"rule_reader": rule_reply})
    assert len(_build(prepared, retry)) == 2 and len(retry.calls) == 1


def test_a_changed_prompt_reads_every_section_again(prepared) -> None:
    fake = FakeLLM({"rule_reader": rule_reply})
    _build(prepared, fake)
    folder = settings.workspace_dir / "rulebook" / prepared[0].workspace_id
    (folder / "prompt_hash.txt").write_text("older prompt", encoding="utf-8")
    settings.llm_cache = False
    try:
        _build(prepared, fake)
    finally:
        settings.llm_cache = True
    assert len(fake.calls) == 4


def test_candidates_reach_past_the_search_hits(prepared, monkeypatch: pytest.MonkeyPatch) -> None:
    """A function behind a route is offered even when search never returns it."""
    monkeypatch.setattr(PlannerToolbox, "search_code_ids", lambda self, query, top_k=8: [])
    fake = FakeLLM({"rule_reader": rule_reply})
    _build(prepared, fake)
    sent = fake.calls[0]["messages"][1]["content"]
    assert "app/main.py::get_item" in sent and "app/database.py::get_db" in sent


def test_all_sections_failing_is_an_error(prepared) -> None:
    with pytest.raises(LLMError):
        _build(prepared, FakeLLM({"rule_reader": lambda _: "not json"}))


def test_sections_skip_short_text_and_readme_setup(prepared, tmp_path: Path) -> None:
    docs = tmp_path / "docs_only"
    docs.mkdir()
    body = "A rule sentence that is long enough to be read: totals are never negative at all."
    (docs / "README.md").write_text(
        f"# Shop\n\n## Installation\n\n{body} install\n\n## Running\n\n{body} run\n\n"
        f"## Pricing\n\n{body}\n\n## Tiny\n\nshort\n", encoding="utf-8")
    assert [s.location for s in doc_sections(prepared[0], docs)] == ["README.md > Shop > Pricing"]


def test_a_quote_may_drop_markdown_emphasis_and_list_markers(prepared, tmp_path: Path) -> None:
    docs = tmp_path / "docs_only"
    docs.mkdir()
    (docs / "r.md").write_text(
        "## Refunds\n\n- Refunds do **not** restock\n  automatically, goods are inspected first.\n"
        "- Refunds need a `delivered` order, otherwise they are refused outright.\n",
        encoding="utf-8")
    quote = ("Refunds do not restock automatically, goods are inspected first. "
             "Refunds need a delivered order")
    reply = json.dumps({"rules": [{"quote": quote, "statement": "s", "layer": "service"}]})
    kb = prepared[0]
    cards = build_rulebook(kb, docs, LLMRouter(settings, completion_fn=FakeLLM(
        {"rule_reader": [reply]})), settings)
    assert [c.quote for c in cards] == [quote]


def test_a_quote_may_join_a_list_intro_with_one_item_but_not_reword_it() -> None:
    source = _plain("All of these hold:\n\n- it is active;\n- it is not expired;\n- it is unused.")
    assert _quoted("All of these hold:\n\n- it is unused.", source)
    assert not _quoted("All of these hold:\n- it was never used.", source)
    assert not _quoted("  \n ", source)


def test_output_is_safe_on_a_non_utf8_console(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import io
    import sys

    buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(buffer, encoding="ascii"))
    _say("250 → 1000 ×")
    sys.stdout.flush()
    assert buffer.getvalue().strip() == b"250 -> 1000 ?"


def test_a_cross_cutting_rule_is_owned_by_its_strongest_link_only() -> None:
    from testpulse.models import RuleCard, RuleLink
    from testpulse.prepare.rulebook import rule_owners

    def card(*links: tuple[str, float]) -> RuleCard:
        return RuleCard(rule_id="R-x-1", quote="q", statement="s", layer="service",
                        doc_location="d", section_hash="h",
                        links=[RuleLink(node_id=n, confidence=c) for n, c in links])

    focused = card(("a", 0.95), ("b", 0.9), ("c", 0.6), ("d", 0.65), ("e", 0.4))
    assert rule_owners(focused) == ["a", "b", "d"]  # c is too far below a; e under 0.5
    assert rule_owners(card(("a", 0.9), ("b", 0.6))) == ["a", "b"]  # exactly at the window
    diffuse = card(*[(n, 0.85) for n in "pqrst"], ("u", 0.9))
    assert rule_owners(diffuse) == ["u"]  # six close links: a convention, strongest only
    assert cards_for("p", [diffuse]) == [] and cards_for("u", [diffuse]) == [diffuse]
