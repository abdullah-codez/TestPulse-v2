from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from testpulse.kb.graph.graph_builder import build_graph
from testpulse.models import RuleCard, RuleLink
from testpulse.plan.ranker import rank_targets

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"
EXTRA = '''

def double_price(price_cents: int) -> int:
    return price_cents * 2


def _round_up(value: int) -> int:
    if value % 2:
        return value + 1
    return value
'''


@pytest.fixture
def app(tmp_path: Path):
    repo = tmp_path / "repo"
    shutil.copytree(MINI_APP, repo)
    logic = repo / "app" / "logic.py"
    logic.write_text(logic.read_text(encoding="utf-8") + EXTRA, encoding="utf-8")
    (repo / "app" / "config.py").write_text(
        "def load(value):\n    if value:\n        return 1\n    return 2\n", encoding="utf-8")
    graph, hashes = build_graph(repo)
    return graph, hashes, repo


def _card(node_id: str) -> RuleCard:
    return RuleCard(rule_id="R-x-1", quote="q", statement="s", layer="service",
                    links=[RuleLink(node_id=node_id, confidence=0.8)], doc_location="d",
                    section_hash="s")


def _ids(app, cards, **kw) -> list[str]:
    graph, hashes, repo = app
    return [t.node_id for t in rank_targets(graph, cards, hashes, 20, source_root=repo, **kw)]


def test_providers_trivial_private_and_config_functions_are_excluded(app) -> None:
    # create_item is also left out: a route with no branch, under 6 lines and no rule is trivial
    assert sorted(_ids(app, [])) == ["app/logic.py::order_total", "app/main.py::get_item"]


def test_a_rule_keeps_trivial_and_private_functions_in(app) -> None:
    cards = [_card("app/logic.py::double_price"), _card("app/logic.py::_round_up")]
    ids = _ids(app, cards)
    assert {"app/logic.py::double_price", "app/logic.py::_round_up"} <= set(ids)
    assert ids[0] == "app/logic.py::_round_up"  # complexity 2 and a rule
    assert "app/database.py::get_db" not in ids


def test_target_fields_and_rule_score(app) -> None:
    graph, hashes, repo = app
    cards = [_card("app/logic.py::order_total")]
    targets = {t.node_id: t for t in rank_targets(graph, cards, hashes, 20, source_root=repo)}
    route = targets["app/main.py::get_item"]
    assert (route.scope, route.route) == ("integration", "GET /items/{item_id}")
    total = targets["app/logic.py::order_total"]
    assert (total.scope, total.route, total.rule_ids) == ("unit", None, ["R-x-1"])
    assert total.score == 4.0 and total.ast_hash and total.start_line < total.end_line


def test_explicit_targets_override_ranking(app) -> None:
    explicit = ["app/database.py::get_db", "app/logic.py::order_total"]
    assert _ids(app, [], explicit=explicit) == explicit
    with pytest.raises(ValueError, match="app/logic.py::order_total"):
        _ids(app, [], explicit=["app/logic.py::order_totl"])
