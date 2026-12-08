from __future__ import annotations

from pathlib import Path

from testpulse.generate.job import executable_lines, target_slug
from testpulse.sandbox.coverage import parse_coverage, parse_coverage_json

SAMPLE = Path(__file__).parent / "fixtures" / "coverage" / "mini_app.json"


def test_sample_from_mini_app() -> None:
    data = parse_coverage_json(SAMPLE, "app/logic.py")
    assert data.lines_by_test == {"test_total": [6, 8], "test_too_many": [6, 7]}
    assert data.executed_lines == [1, 4, 6, 7, 8]
    assert data.executed_arcs == [(6, 7), (6, 8)]
    assert parse_coverage_json(SAMPLE, "app/missing.py").executed_lines == []


def test_paths_of_both_backends_are_normalised() -> None:
    entry = {"executed_lines": [2], "contexts": {"2": ["test_a.py::test_x[1]|setup", ""]}}
    for key in ("C:\\Temp\\tp_local_ab\\app\\app\\main.py", "/work/app/app/main.py",
                "../app/app/main.py"):
        data = parse_coverage({"files": {key: entry}}, "app/main.py")
        assert data.executed_lines == [2] and data.lines_by_test == {"test_x": [2]}
    # a file one level deeper is not the file at the root
    assert not parse_coverage({"files": {"/work/app/app/main.py": entry}}, "main.py").executed_lines


def test_executable_lines_and_slug() -> None:
    source = ('def f(x):\n    """Doc."""\n    y = [\n        x,\n    ]\n    if y:\n'
              '        def g():\n            return 1\n    return y\n')
    assert executable_lines(source, 1, 9) == {3, 6, 7, 9}
    assert target_slug("app/services/pricing.py::tax_cents") == "app_services_pricing_py__tax_cents"
