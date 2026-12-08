"""The evidence ladder's plain-code steps."""

from __future__ import annotations

import pytest

from testpulse.models import Candidate, ExecOutcome, GeneratedTest, RuleCard, RuleExample, Target
from testpulse.triage.ladder import answer_strength, assign_tier, flags_for, structure_ok

NODE = "app/logic.py::order_total"


def _candidate(n: int = 1, *, expected: str = "81", observed: str = "80", layer: str = "service",
               confidence: float = 0.9, from_example: bool = False, samples=(),
               kind: str = "assertion", location: str = "test_pin.py:5") -> Candidate:
    card = RuleCard(rule_id="R-1", quote="q", statement="s", layer=layer, section_hash="h",
                    doc_location="d", examples=[RuleExample(input="1007", output="81")],
                    links=[{"node_id": NODE, "confidence": confidence}])
    test = GeneratedTest(name="test_a", target=NODE, kind="bug_hunt", pinned=True,
                         from_example=from_example,
                         source=f"def test_a():\n    assert f(1007) == {expected}\n")
    return Candidate(id=f"C-x-{n}", target=NODE, test=test, rule=card, expected_repr=expected,
                     observed_repr=observed, oracle_samples=list(samples),
                     failure=ExecOutcome(name="test_a", outcome="failed", failure_kind=kind,
                                         message="assert 80 == 81", location=location))


def _target(scope: str = "unit") -> Target:
    return Target(node_id=NODE, scope=scope, score=1, ast_hash="h", file="app/logic.py",
                  start_line=1, end_line=2)


@pytest.mark.parametrize(("strength", "flags", "score", "tier"), [
    ("example", [], 0.9, "confirmed"),
    ("example", ["repeated", "example_mismatch"], 0.5, "confirmed"),
    ("example", ["weak_link"], 0.9, "high"),
    ("consistent", [], 0.9, "high"),
    ("consistent", [], 0.2, "medium"),
    ("example", [], -0.2, "medium"),
    ("single", [], 0.9, "medium"),
    ("single", [], -0.9, "medium"),
    ("split", [], 0.9, "needs_decision"),
    ("example", [], -0.5, "needs_decision"),
    ("consistent", [], -0.8, "needs_decision"),
    ("example", ["float_value"], -0.8, "needs_decision"),
    ("consistent", ["float_value"], -0.8, None),
    ("single", ["weak_link"], -0.5, None),
    ("split", ["layer_mismatch"], -0.9, None),
])
def test_tier_table(strength: str, flags: list[str], score: float, tier: str | None) -> None:
    assert assign_tier(strength, flags, score) == tier


def test_structure_needs_the_pinned_assertion_in_the_test_file() -> None:
    assert structure_ok(_candidate()) == (True, "")
    assert not structure_ok(_candidate(kind="exception_in_target"))[0]
    assert not structure_ok(_candidate(location="app/logic.py:3"))[0]
    edited = _candidate()
    edited.expected_repr = "82"
    assert not structure_ok(edited)[0]


def test_answer_strength() -> None:
    assert answer_strength(_candidate(from_example=True, samples=["7"])) == "example"
    assert answer_strength(_candidate()) == "single"
    assert answer_strength(_candidate(samples=["81", "81"])) == "consistent"
    assert answer_strength(_candidate(samples=["81", "not applicable"])) == "split"


def test_flags() -> None:
    plain = _candidate()
    assert flags_for(plain, [plain], [plain.rule], _target()) == []
    odd = _candidate(observed="80.5", layer="api", confidence=0.55)
    assert flags_for(odd, [odd], [], _target()) == ["float_value", "layer_mismatch", "weak_link"]
    assert "layer_mismatch" in flags_for(plain, [], [], _target("integration"))
    stamp = _candidate(observed="'2026-01-15T12:00:00'")
    assert "time_or_id_like" in flags_for(stamp, [], [], _target())
    other = _candidate(2)
    assert "repeated" in flags_for(plain, [plain, other], [], _target())
    clash = plain.rule.model_copy(update={
        "rule_id": "R-2", "examples": [RuleExample(input="1007", output="80")]})
    assert "conflicting_rule" in flags_for(plain, [plain], [plain.rule, clash], _target())
