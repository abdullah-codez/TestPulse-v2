from __future__ import annotations

import ast

import pytest

from testpulse.generate.observe import observe_calls, rewrite_observes
from testpulse.models import GeneratedTest


def _test(source: str) -> GeneratedTest:
    return GeneratedTest(name="test_x", target="a.py::f", kind="protect", source=source)


def test_rewrite_keeps_comments_and_orders_values() -> None:
    before = """def test_x(db_session):
    order = make_order(db_session)
    observe(tax_cents(10_000))
    # keep this comment
    observe(sorted(ids(order)))  # and this one"""
    assert rewrite_observes(_test(before), ["800", "[1, 2]"]) == """def test_x(db_session):
    order = make_order(db_session)
    assert tax_cents(10_000) == 800
    # keep this comment
    assert sorted(ids(order)) == [1, 2]  # and this one"""


def test_multi_line_argument_is_wrapped() -> None:
    before = """@pytest.mark.obligations("O1")
def test_x():
    observe([
        total(1),
        total(2),
    ])"""
    after = rewrite_observes(_test(before), ["[1, 2]"])
    assert "assert (" in after and after.rstrip().endswith(") == [1, 2]")
    ast.parse(after)


def test_loosely_binding_arguments_get_parentheses() -> None:
    after = rewrite_observes(_test("def test_x():\n    observe(a == b)\n    observe(x or 'é')"),
                             ["False", "'é'"])
    assert "assert (a == b) == False" in after and "assert (x or 'é') == 'é'" in after


def test_only_top_level_statements_and_the_count_must_match() -> None:
    source = "def test_x():\n    if 1:\n        observe(1)\n    observe(f(2))\n"
    assert len(observe_calls(source)) == 1
    with pytest.raises(ValueError):
        rewrite_observes(_test(source), ["1", "2"])
