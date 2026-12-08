"""evals/score.py on a stub app with two seeded bugs and hand-written tests."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from testpulse.config import settings

_SPEC = importlib.util.spec_from_file_location(
    "tp_score", Path(__file__).parents[1] / "evals" / "score.py")
score = importlib.util.module_from_spec(_SPEC)
sys.modules["tp_score"] = score
_SPEC.loader.exec_module(score)

APP = "def double(x):\n    return x + x + 1\n\n\ndef half(x):\n    return x // 3\n"
BUGS = [
    {"id": "B1", "fix": {"file": "calc.py", "buggy": "x + x + 1", "fixed": "x + x"}},
    {"id": "B2", "fix": {"file": "calc.py", "buggy": "x // 3", "fixed": "x // 2"}},
]
TESTS = """from calc import double, half


def test_double():
    assert double(2) == 4


def test_half():
    assert half(6) == 3


def test_locks_in_double():
    assert double(2) == 5


def test_wrong_always():
    assert half(0) == 7
"""


def test_the_catch_diagonal(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    (app / "calc.py").write_text(APP, encoding="utf-8")
    modules = [score.Module("test_calc.py", TESTS, {"test_double", "test_half"})]
    variants = score.build_variants(app, BUGS, tmp_path / "variants")
    passed = score.run_variants(variants, modules, {}, {}, settings)
    report = score.score(passed, modules, BUGS)

    assert {r["id"]: r["tests"] for r in report["bugs"]} == {
        "B1": ["test_calc.py::test_double"], "B2": ["test_calc.py::test_half"]}
    assert report["caught_by_pinned"] == 2
    # by the definition, a test that locks a bug in also fails on the fixed app
    assert report["broken"] == ["test_calc.py::test_locks_in_double",
                                "test_calc.py::test_wrong_always"]
    assert report["encodes_bug_protect"] == ["test_calc.py::test_locks_in_double"]
    assert report["encodes_bug_pinned"] == []
    assert "Bugs caught: 2 of 2" in score.to_markdown(report, "r")


def test_a_missing_buggy_string_fails_loudly(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    (app / "calc.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="B1"):
        score.build_variants(app, BUGS, tmp_path / "variants")


def test_precision_counts_findings_whose_pinned_test_catches_a_bug() -> None:
    report = {"bugs": [{"tests": ["test_C_a_py__f_1.py::test_x"]}]}
    findings = [{"id": "F-a_py__f-1", "tier": "confirmed"}, {"id": "F-a_py__f-2", "tier": "medium"}]
    assert score.precision(findings, report) == {
        "confirmed": [1, 1], "medium": [0, 1], "all": [1, 2]}
