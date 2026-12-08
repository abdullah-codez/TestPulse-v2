"""Code facts and doc-chunking behaviour (ported from v1)."""

from __future__ import annotations

from pathlib import Path

from testpulse.kb.code_facts import (
    collect_module_constants,
    collect_type_context,
    derive_test_harness,
)
from testpulse.kb.graph.graph_builder import build_graph
from testpulse.kb.rag.chunker import chunk_markdown_file
from testpulse.kb.rag.retriever import _doc_queries

APP = Path(__file__).resolve().parents[1] / "fixtures" / "shoplite"


def test_heading_only_sections_are_not_chunked(tmp_path: Path) -> None:
    doc = tmp_path / "rules.md"
    doc.write_text("# Rules\n\nIntro.\n\n## Pricing\n\n### Sales tax\n\nTax is 8 %.\n\n## Empty\n", encoding="utf-8")
    sections = [c["metadata"]["section"] for c in chunk_markdown_file(doc, "rules.md")]
    assert sections == ["Rules", "Sales tax"]
    tax = next(c for c in chunk_markdown_file(doc, "rules.md") if c["metadata"]["section"] == "Sales tax")
    assert "Pricing" in tax["metadata"]["section_path"]  # parent title survives in the breadcrumb


def test_doc_queries_cover_callees_and_put_providers_last() -> None:
    G, _ = build_graph(APP)
    unit = [n.split("::")[1] for n, _ in _doc_queries(G, "app/services/pricing.py::price_order", 1)]
    assert unit[0] == "price_order"
    assert {"tax_cents", "shipping_cents", "validate_coupon"} <= set(unit)
    route = [n for n, _ in _doc_queries(G, "app/routers/orders.py::checkout", 2)]
    assert "app/services/pricing.py::price_order" in route
    assert "app/database.py::get_db" not in route[:4]


def test_code_facts_constants_classes_and_harness() -> None:
    G, _ = build_graph(APP)
    constants = "\n".join(collect_module_constants(
        G, APP, ["app/services/pricing.py::price_order", "app/services/pricing.py::tax_cents"]))
    assert "TAX_RATE_BPS = 800" in constants
    # ALLOWED_TRANSITIONS is read by the callee can_transition (the gatherer passes callees too)
    transitions = "\n".join(collect_module_constants(
        G, APP, ["app/services/orders.py::transition_order", "app/services/orders.py::can_transition"]))
    assert "ALLOWED_TRANSITIONS" in transitions and "REFUND_WINDOW_DAYS = 30" in transitions
    classes = "\n".join(collect_type_context(G, APP, "app/services/inventory.py::reserve_stock", False))
    assert "class Product" in classes
    harness = derive_test_harness(G, APP)
    assert harness["app_object"] == "app.main:app"
    assert harness["db_dependency"] == "app.database:get_db"
    assert harness["orm_base"] == "app.database:Base"
    assert "app.models:Product" in harness["orm_models"]
    assert "DATABASE_URL" in harness["env_vars_read"]


FIXTURES = Path(__file__).parent / "fixtures"


def _facts(name: str) -> dict[str, str]:
    root = FIXTURES / name
    G, _ = build_graph(root)
    return derive_test_harness(G, root)


def test_legacy_declarative_base_and_app_factory() -> None:
    facts = _facts("legacy_app")
    assert facts["orm_models"] == "app.models:Author, app.models:Note"  # no mixin, no abstract
    assert facts["orm_base"] == "app.db:Base" and facts["orm_style"] == "sqlalchemy"
    assert facts["app_factory"] == "app.factory:create_app" and "app_object" not in facts
    assert facts["db_dependency"] == "app.db:get_session"


def test_sqlmodel_tables_only() -> None:
    facts = _facts("sqlmodel_app")
    assert facts["orm_models"] == "app.models:Hero, app.models:Team"  # not TeamBase/HeroRead
    assert facts["orm_style"] == "sqlmodel" and facts["orm_base"] == "sqlmodel:SQLModel"
    assert facts["app_object"] == "app.main:app"


def test_mini_app_declarative_base_class() -> None:
    facts = _facts("mini_app")
    assert facts["orm_models"] == "app.models:Item" and facts["orm_base"] == "app.database:Base"
