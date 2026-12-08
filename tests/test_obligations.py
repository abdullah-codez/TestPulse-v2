from __future__ import annotations

from pathlib import Path

from testpulse.models import RuleCard, RuleExample, RuleLink, Target
from testpulse.plan.obligations import build_obligations

SOURCE = '''from fastapi import HTTPException, status

MAX_QTY = 99


@decorator
def place(qty, stock, mode):
    if qty > MAX_QTY:
        raise ValueError("too many")
    elif qty <= 0:
        raise HTTPException(status_code=404, detail="x")
    else:
        pass
    while stock < qty:
        stock += 1
    assert qty > 0
    if qty > stock:
        try:
            raise
        except KeyError:
            raise HTTPException(status.HTTP_409_CONFLICT)

    def inner():
        if mode == 1:
            raise KeyError

    return 1 if mode else 2
'''


def _target(name: str = "place", start: int = 7) -> Target:
    return Target(node_id=f"m.py::{name}", scope="unit", score=1, ast_hash="h", file="m.py",
                  start_line=start, end_line=27)


def _card(rule_id: str, confidence: float, examples: list[tuple[str, str]]) -> RuleCard:
    return RuleCard(rule_id=rule_id, quote="q", statement=f"statement {rule_id}", layer="service",
                    examples=[RuleExample(input=i, output=o) for i, o in examples],
                    links=[RuleLink(node_id="m.py::place", confidence=confidence)],
                    doc_location="d", section_hash="s")


def test_structural_obligations_use_file_lines_and_skip_nested(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(SOURCE, encoding="utf-8")
    found = build_obligations(_target(), tmp_path, [])
    assert [(o.kind, o.line, o.side or o.exception) for o in found] == [
        ("boundary", 8, None),
        ("branch", 8, "false"),
        ("branch", 8, "true"),
        ("raise", 9, "ValueError"),
        ("boundary", 10, None),
        ("branch", 10, "false"),
        ("branch", 10, "true"),
        ("raise", 11, "HTTPException:404"),
        ("branch", 14, "false"),  # `stock < qty` compares two variables: no boundary
        ("branch", 14, "true"),
        ("branch", 17, "false"),
        ("branch", 17, "true"),
        ("raise", 21, "HTTPException:409"),  # the bare re-raise on line 19 is skipped
    ]
    assert [o.id for o in found] == [f"O{n}" for n in range(1, 14)]
    assert found[0].detail == "boundary qty > MAX_QTY (line 8)"
    assert found[2].detail == "if qty > MAX_QTY (line 8): true side"
    assert found[9].detail == "while stock < qty (line 14): true side"


def test_rule_obligations_follow_one_per_example(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("def place():\n    return 1\n", encoding="utf-8")
    cards = [_card("R-a-1", 0.9, [("1006", "80"), ("1007", "81")]), _card("R-a-2", 0.5, []),
             _card("R-a-3", 0.4, [])]
    found = build_obligations(_target(start=1), tmp_path, cards)
    assert [(o.rule_id, o.example_index, o.line) for o in found] == [
        ("R-a-1", 0, None), ("R-a-1", 1, None), ("R-a-2", None, None)]
    assert found[1].detail == "R-a-1: statement R-a-1 — example: 1007 → 81"
