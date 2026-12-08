"""Coverage JSON (`coverage json --show-contexts`) -> CoverageData for one file (CONTRACTS §8)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from testpulse.models import CoverageData

# Everything up to and including the app copy of either sandbox backend.
_APP_PREFIX = re.compile(r"^(?:.*?/(?:work|tp_local_[^/]+)/app/|\.\./app/)")


def _relative(key: str) -> str:
    return _APP_PREFIX.sub("", key.replace("\\", "/"), count=1)


def _test_name(context: str) -> str | None:
    """"test_tax.py::test_normal|run" -> "test_normal"; "" (import time) -> None."""
    if "::" not in context:
        return None
    return context.rsplit("::", 1)[1].split("|")[0].split("[")[0]


def parse_coverage(data: dict[str, Any], target_file: str) -> CoverageData:
    wanted = target_file.replace("\\", "/")
    entry = next((v for k, v in data.get("files", {}).items() if _relative(k) == wanted), None)
    if entry is None:
        return CoverageData(lines_by_test={}, executed_lines=[], executed_arcs=[])
    by_test: dict[str, set[int]] = {}
    for line, contexts in (entry.get("contexts") or {}).items():
        for context in contexts:
            name = _test_name(context)
            if name:
                by_test.setdefault(name, set()).add(int(line))
    return CoverageData(
        lines_by_test={name: sorted(lines) for name, lines in by_test.items()},
        executed_lines=sorted(entry.get("executed_lines") or []),
        executed_arcs=[(a, b) for a, b in entry.get("executed_branches") or []],
    )


def parse_coverage_json(path: Path, target_file: str) -> CoverageData:
    return parse_coverage(json.loads(Path(path).read_text(encoding="utf-8")), target_file)
