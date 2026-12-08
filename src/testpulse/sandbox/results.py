"""
Parse a pytest JUnit report into per-test outcomes and classify failures (ported from v1).

The failure kind answers "who failed?":
- assertion / did_not_raise / exception_in_target: the code under test did not do what the
  test expects;
- exception_in_test / setup_error / collection_error: the test could not judge the target.
"""

from __future__ import annotations

import ast
import re
import xml.etree.ElementTree as ET

from testpulse.models import ExecOutcome

# Long-traceback location lines: "path/to/file.py:12: in func" or "path/to/file.py:12: ExcType"
_LOCATION = re.compile(r"^(?P<path>[^\s:][^\n]*?\.py):(?P<line>\d+): ?(?P<what>.*)$", re.MULTILINE)
_LIBRARY_MARKERS = ("site-packages", "dist-packages", "/lib/python", "\\lib\\", "\\Lib\\",
                    "<frozen", "_pytest", "pluggy")


def _is_library(path: str) -> bool:
    return any(marker in path for marker in _LIBRARY_MARKERS)


def _app_relative(path: str, app_dir: str) -> str:
    """Repo-relative form of a traceback path ("../app/x.py" or "<app_dir>/x.py" -> "x.py")."""
    posix = path.replace("\\", "/")
    for prefix in (app_dir.replace("\\", "/").rstrip("/") + "/", "../app/"):
        if posix.lower().startswith(prefix.lower()):
            return posix[len(prefix) :]
    return posix


def test_function_names(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    return [n.name for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name.startswith("test_")]


test_function_names.__test__ = False  # not a test, despite the name


def classify(outcome: str, text: str, test_files: set[str]) -> tuple[str | None, str | None]:
    """Returns (failure_kind, innermost project frame "file:line")."""
    if outcome in ("passed", "skipped"):
        return None, None
    if outcome == "error":
        broken_import = "collection failure" in text.lower() or "ImportError" in text
        return ("collection_error" if broken_import else "setup_error"), None

    frames = list(_LOCATION.finditer(text))
    project = [m for m in frames if not _is_library(m.group("path"))]
    exc_type = ""
    for m in reversed(frames):
        what = m.group("what")
        if what and not what.startswith("in "):
            exc_type = what.strip().split(":")[0].split(".")[-1]
            break
    innermost = project[-1] if project else None
    location = f"{innermost.group('path')}:{innermost.group('line')}" if innermost else None
    if "DID NOT RAISE" in text:
        return "did_not_raise", location
    if innermost is None:
        return ("assertion" if exc_type == "AssertionError" else "exception_in_test"), None
    in_test = innermost.group("path").replace("\\", "/").split("/")[-1] in test_files
    if in_test:
        return ("assertion" if exc_type in ("AssertionError", "") else "exception_in_test"), location
    return "exception_in_target", location


def parse_results(junit_xml: str | None, test_files: dict[str, str], *, app_dir: str,
                  expected: list[str] | None = None, log: str = "",
                  timed_out: bool = False) -> list[ExecOutcome]:
    """Per-test outcomes; tests that never ran are reported as errors."""
    files = set(test_files)
    results: dict[str, ExecOutcome] = {}
    module_errors: list[str] = []

    if junit_xml:
        for case in ET.fromstring(junit_xml).iter("testcase"):
            name = case.get("name", "")
            classname = case.get("classname", "")
            failure, error, skipped = case.find("failure"), case.find("error"), case.find("skipped")
            if failure is not None:
                outcome, node = "failed", failure
            elif error is not None:
                outcome, node = "error", error
            elif skipped is not None:
                outcome, node = "skipped", skipped
            else:
                outcome, node = "passed", None
            message = node.get("message", "") if node is not None else ""
            text = f"{message}\n{node.text or ''}" if node is not None else ""
            # A module that failed to import shows up as one error entry named after the module
            if outcome == "error" and (not classname or f"{name.split('.')[-1]}.py" in files):
                module_errors.append(text)
                continue
            kind, location = classify(outcome, text, files)
            if location:
                path, _, line = location.rpartition(":")
                location = f"{_app_relative(path, app_dir)}:{line}"
            results[name] = ExecOutcome(name=name, outcome=outcome, failure_kind=kind,
                                        message=message[:500], location=location)

    wanted = expected if expected is not None else [
        n for code in test_files.values() for n in test_function_names(code)
    ]
    ran = {name.split("[")[0] for name in results}
    for name in wanted:
        if name in ran:
            continue
        if timed_out:
            kind, reason = "timeout", "the run timed out before this test completed"
        else:
            kind, reason = "collection_error", (module_errors[0] if module_errors else log)
        lines = reason.strip().splitlines()
        results[name] = ExecOutcome(name=name, outcome="error", failure_kind=kind,
                                    message=(lines[-1] if lines else kind)[:500])
    return list(results.values())
