"""
Knowledge-graph hardening tests (Common Knowledge Base, layer 1).

Uses a deliberately tricky multi-package repository to verify:
- typed / *args / **kwargs parameter extraction
- duplicate symbol ids (@property getter + setter) are disambiguated
- declarations inside module-level try/except blocks are extracted
- package-aware relative import resolution ('..pkg.mod', 'from .. import pkg')
- receiver-aware call resolution (typed Depends params, factory return types, self + inheritance)
- route detection on arbitrarily named routers, with router prefix
- client test code is flagged and never selected as a target
- blast radius follows behavioural edges only
- AST logic fingerprints catch // , string contents and indentation changes
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import networkx as nx
import pytest

from testpulse.kb.graph.ast_extractor import CodeASTExtractor, is_test_path, module_path_from_rel
from testpulse.kb.graph.ast_hasher import calculate_ast_body_hash
from testpulse.kb.graph.diff import compute_graph_diff
from testpulse.kb.graph.graph_builder import build_graph
from testpulse.kb.graph.queries import (
    compute_blast_radius,
    select_integration_targets,
    select_unit_targets,
)

PRICING_PY = '''\
class Base:
    def round_money(self, value: float) -> float:
        return round(value, 2)


class PricingService(Base):
    """Prices orders."""

    currency = "USD"

    def __init__(self, rate: float = 0.1) -> None:
        self.rate = rate

    @property
    def label(self) -> str:
        return "pricing"

    @label.setter
    def label(self, value: str) -> None:
        self._label = value

    def price(self, amount: float, *extras: float, **opts: str) -> float:
        if amount < 0:
            raise ValueError("negative amount")
        total = amount + sum(extras)
        return self.round_money(total * (1 - self.rate))


def make_pricing() -> PricingService:
    return PricingService()


try:
    import ujson as json_impl
except ImportError:
    def json_fallback(payload):
        return str(payload)
'''

ROUTES_PY = '''\
from fastapi import APIRouter, Depends

from .. import services
from ..services.pricing import PricingService, make_pricing

orders_router = APIRouter(prefix="/orders", tags=["orders"])


@orders_router.post("/quote")
def quote(amount: float, svc: PricingService = Depends(make_pricing)) -> dict:
    if amount > 1000:
        return {"total": svc.price(amount), "review": True}
    return {"total": svc.price(amount)}


def helper(amount):
    local = make_pricing()
    return local.price(amount)
'''

CLIENT_TEST_PY = '''\
from app.services.pricing import PricingService


def test_price():
    assert PricingService().price(10) == 9.0


def complicated_test_helper(x):
    if x > 1:
        if x > 2:
            if x > 3:
                return 3
    return 0
'''


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def tricky_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, "app/__init__.py", "")
    _write(root, "app/services/__init__.py", "from .pricing import PricingService\n")
    _write(root, "app/services/pricing.py", PRICING_PY)
    _write(root, "app/api/__init__.py", "")
    _write(root, "app/api/routes.py", ROUTES_PY)
    _write(root, "tests/test_pricing.py", CLIENT_TEST_PY)
    return root


@pytest.fixture
def tricky_graph(tricky_repo: Path) -> nx.DiGraph:
    G, _ = build_graph(tricky_repo)
    return G


PRICE = "app/services/pricing.py::PricingService::price"
ROUND = "app/services/pricing.py::Base::round_money"
QUOTE = "app/api/routes.py::quote"
HELPER = "app/api/routes.py::helper"


def _edge(G: nx.DiGraph, u: str, v: str) -> dict[str, object]:
    assert G.has_edge(u, v), f"missing edge {u} -> {v}"
    return dict(G.edges[u, v])


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def test_typed_and_variadic_parameters_are_extracted(tricky_graph: nx.DiGraph) -> None:
    attrs = tricky_graph.nodes[PRICE]
    assert attrs["parameters"] == ["self", "amount", "*extras", "**opts"]
    assert attrs["param_types"] == {"amount": "float", "extras": "float", "opts": "str"}
    assert attrs["signature"].startswith("def price(self, amount: float")
    assert attrs["qualified_name"] == "PricingService.price"
    assert attrs["module_path"] == "app.services.pricing"


def test_property_setter_does_not_overwrite_getter(tricky_graph: nx.DiGraph) -> None:
    label_nodes = sorted(n for n in tricky_graph.nodes if "::PricingService::label" in n)
    assert len(label_nodes) == 2
    assert any("@L" in n for n in label_nodes)


def test_declarations_inside_try_blocks_are_extracted(tricky_graph: nx.DiGraph) -> None:
    assert "app/services/pricing.py::json_fallback" in tricky_graph.nodes


def test_assertions_do_not_inflate_complexity(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", "def f(x):\n    assert x\n    assert x > 1\n    return x\n")
    nodes = CodeASTExtractor(tmp_path).extract_all()
    f = next(n for n in nodes if n.label == "f")
    assert f.cyclomatic_complexity == 1


def test_path_helpers() -> None:
    assert is_test_path("tests/test_x.py")
    assert is_test_path("pkg/conftest.py")
    assert is_test_path("app/foo_test.py")
    assert not is_test_path("app/services/pricing.py")
    assert module_path_from_rel("app/services/pricing.py") == "app.services.pricing"
    assert module_path_from_rel("app/services/__init__.py") == "app.services"


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def test_relative_imports_resolve_to_files(tricky_graph: nx.DiGraph) -> None:
    routes = "app/api/routes.py"
    assert _edge(tricky_graph, routes, "app/services/pricing.py")["relation"] == "imports_from"
    # `from .. import services` binds the package
    assert _edge(tricky_graph, routes, "app/services/__init__.py")["relation"] == "imports_from"


def test_typed_depends_parameter_resolves_method_call(tricky_graph: nx.DiGraph) -> None:
    edge = _edge(tricky_graph, QUOTE, PRICE)
    assert edge["relation"] == "calls"
    assert edge["confidence"] == "EXTRACTED"


def test_factory_return_type_resolves_local_variable_call(tricky_graph: nx.DiGraph) -> None:
    edge = _edge(tricky_graph, HELPER, PRICE)
    assert edge["confidence"] == "EXTRACTED"


def test_self_call_resolves_through_inheritance(tricky_graph: nx.DiGraph) -> None:
    assert _edge(tricky_graph, PRICE, ROUND)["confidence"] == "EXTRACTED"
    inherits = _edge(tricky_graph, "app/services/pricing.py::PricingService", "app/services/pricing.py::Base")
    assert inherits["relation"] == "inherits"


def test_depends_provider_edge(tricky_graph: nx.DiGraph) -> None:
    edge = _edge(tricky_graph, QUOTE, "app/services/pricing.py::make_pricing")
    assert "depends_on" in edge["relations"]  # type: ignore[operator]


def test_route_on_custom_router_name_with_prefix(tricky_graph: nx.DiGraph) -> None:
    attrs = tricky_graph.nodes[QUOTE]
    assert attrs["is_entry_point"] is True
    assert attrs["http_method"] == "POST"
    assert attrs["route_path"] == "/quote"
    assert attrs["full_route_path"] == "/orders/quote"
    assert attrs["dependencies"] == ["make_pricing"]


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def test_client_tests_are_flagged_and_never_targets(tricky_graph: nx.DiGraph) -> None:
    assert tricky_graph.nodes["tests/test_pricing.py::complicated_test_helper"]["is_test"] is True
    unit_ids = [t["node_id"] for t in select_unit_targets(tricky_graph, max_targets=50)]
    assert all(not n.startswith("tests/") for n in unit_ids)
    assert PRICE in unit_ids
    # Route handlers are integration targets, not unit targets
    assert QUOTE not in unit_ids


def test_integration_targets_include_multi_hop_downstream(tricky_graph: nx.DiGraph) -> None:
    targets = select_integration_targets(tricky_graph, max_targets=5)
    quote = next(t for t in targets if t["node_id"] == QUOTE)
    assert quote["full_route_path"] == "/orders/quote"
    # quote -> price -> round_money (2 hops)
    assert any(d.endswith("::round_money") for d in quote["downstream_targets"])


def test_blast_radius_excludes_structural_nodes(tricky_graph: nx.DiGraph) -> None:
    radius = compute_blast_radius(tricky_graph, [PRICE])
    assert {PRICE, QUOTE, HELPER, ROUND} <= radius
    assert all(tricky_graph.nodes[n]["node_type"] in ("function", "method", "class") for n in radius)
    assert "app/services/pricing.py" not in radius


# ---------------------------------------------------------------------------
# Logic fingerprints & diff
# ---------------------------------------------------------------------------

def test_hash_detects_floor_division_constant_change() -> None:
    assert calculate_ast_body_hash("def f(a):\n    return a // 2\n") != calculate_ast_body_hash("def f(a):\n    return a // 3\n")


def test_hash_keeps_string_contents_with_comment_markers() -> None:
    a = 'def f():\n    return "http://a.example#x"\n'
    b = 'def f():\n    return "http://b.example#x"\n'
    assert calculate_ast_body_hash(a) != calculate_ast_body_hash(b)


def test_hash_detects_indentation_semantics() -> None:
    inside = "def f(x):\n    if x:\n        y = 1\n        return y\n    return 0\n"
    outside = "def f(x):\n    if x:\n        y = 1\n    return y\n    return 0\n"
    assert calculate_ast_body_hash(inside) != calculate_ast_body_hash(outside)


def test_hash_ignores_comments_docstrings_and_formatting() -> None:
    a = "def f(x):\n    return x+1\n"
    b = textwrap.dedent('''
        def f(x):
            """New docstring."""
            # explanatory comment
            return x   +   1  # trailing comment
    ''')
    assert calculate_ast_body_hash(a) == calculate_ast_body_hash(b)


def test_method_edit_marks_only_the_method_modified(tricky_repo: Path) -> None:
    G_old, h_old = build_graph(tricky_repo)
    pricing = tricky_repo / "app/services/pricing.py"
    pricing.write_text(PRICING_PY.replace("(1 - self.rate)", "(1 + self.rate)"), encoding="utf-8")
    G_new, h_new = build_graph(tricky_repo)

    diff = compute_graph_diff(G_old, G_new, h_old, h_new)
    assert diff.modified_nodes == {PRICE}
    assert QUOTE in diff.blast_radius and HELPER in diff.blast_radius


def test_routes_inside_an_app_factory_are_entry_points() -> None:
    root = Path(__file__).parent / "fixtures" / "legacy_app"
    G, hashes = build_graph(root)
    node = "app/factory.py::create_app::read_note"
    attrs = G.nodes[node]
    assert attrs["is_entry_point"] and attrs["http_method"] == "GET"
    assert attrs["full_route_path"] == "/notes/{note_id}"
    assert "get_session" in attrs["dependencies"] and node in hashes
    # plain nested helpers are not added
    assert [n for n in G.nodes if n.startswith("app/factory.py::create_app::")] == [node]
