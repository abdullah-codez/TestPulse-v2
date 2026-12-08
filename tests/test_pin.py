"""Literals, the exact pinned text, and the guard that keeps pinned tests unchanged."""

from __future__ import annotations

import ast
from types import SimpleNamespace

import pytest

from testpulse.generate.protect import process_new_tests
from testpulse.generate.writer import write_tests
from testpulse.hunt.oracle import OracleOut
from testpulse.hunt.pin import _discards_changes, drop_reloads, pin_test, to_python_literal
from testpulse.models import GeneratedTest, RuleCard

RULE = RuleCard(rule_id="R-abc-1", quote="rounded half-up", statement="Tax is rounded half-up.",
                layer="service", doc_location="Pricing > Sales tax", section_hash="s")
TWIN = GeneratedTest(
    name="test_tax", target="a.py::f", kind="bug_hunt", observed=["80"],
    source="@pytest.mark.tp_bug_hunt\ndef test_tax():\n    observe(tax_cents(1007))")


@pytest.mark.parametrize("expected, observed, source", [
    (None, None, "None"),
    (True, None, "True"),
    (81, "80", "81"),
    (81.0, "80", "81"),
    (81.5, "80", "81.5"),
    (81.0, "80.5", "81.0"),
    ("ValueError", "'no exception'", "'ValueError'"),
    ([[1, 2.0]], "[(1, 3)]", "[(1, 2)]"),
    ({"a": [False, None]}, None, "{'a': [False, None]}"),
    ({"1": 2}, "{1: 3}", "{1: 2}"),
])
def test_to_python_literal(expected, observed, source) -> None:
    assert to_python_literal(expected, observed) == source


def test_pin_test_writes_the_assert_and_two_comments() -> None:
    out = OracleOut(applicable=True, expected=81, derivation="1007 * 8% = 80.56\n-> 81",
                    from_example=True)
    pinned = pin_test(TWIN, "81", RULE, out)
    assert pinned.source == (
        "@pytest.mark.tp_bug_hunt\ndef test_tax():\n"
        "    # Rule R-abc-1 (Pricing > Sales tax): 1007 * 8% = 80.56 -> 81\n"
        "    # Observed on current code: 80\n"
        "    assert tax_cents(1007) == 81")
    assert pinned.pinned and pinned.expected_repr == "81" and pinned.from_example
    assert not TWIN.pinned and "observe(" in TWIN.source


def test_a_pinned_test_is_never_processed_or_sent_to_the_writer() -> None:
    pinned = TWIN.model_copy(update={"pinned": True})
    job = SimpleNamespace(tests={pinned.name: pinned})
    with pytest.raises(ValueError, match="pinned"):
        process_new_tests(job, [pinned], "draft")
    with pytest.raises(ValueError, match="pinned"):
        write_tests(job, "fix", f"### test_tax\n{pinned.source}\nERROR: failed")


@pytest.mark.parametrize("after, rejected", [
    ("    db.expire_all()", True),
    ("    db.refresh(item)", True),
    ("    db.flush()\n    db.expire_all()", False),
    ("    db.commit()\n    db.rollback()", True),
    ("    x = item.stock", False),
])
def test_reloading_after_the_call_is_rejected(after: str, rejected: bool) -> None:
    source = f"def test_x(db):\n    db.rollback()\n    reserve([item])\n{after}\n"
    function = ast.parse(source).body[0]
    assert bool(_discards_changes(function, "reserve")) is rejected


def test_reloads_after_the_call_are_dropped_until_a_flush() -> None:
    source = ("def test_x(db):\n    db.refresh(a)\n    reserve([a])\n    for p in (a,):\n"
              "        db.refresh(p)\n    db.expire_all()\n    db.flush()\n    db.expire_all()\n"
              "    observe(a.stock)")
    assert drop_reloads(source, "reserve") == (
        "def test_x(db):\n    db.refresh(a)\n    reserve([a])\n    for p in (a,):\n"
        "        pass\n    pass\n    db.flush()\n    db.expire_all()\n    observe(a.stock)")
