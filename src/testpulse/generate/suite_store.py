"""Saved protect suites, one file per target, with an index (CONTRACTS §2)."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.generate.job import TargetJob, target_slug
from testpulse.generate.writer import assemble_module
from testpulse.models import RuleCard

_LOCK = threading.Lock()  # every target worker updates the same index.json


def rule_hash(cards: list[RuleCard]) -> str:
    lines = sorted(f"{c.rule_id}:{c.statement}" for c in cards)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _read_index(directory: Path) -> dict:
    path = directory / "index.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_suite(job: TargetJob, workspace_id: str, run_id: str) -> Path:
    """Replace the target's saved suite. A run that kept nothing leaves the old one alone."""
    directory = job.settings.workspace_dir / "suites" / workspace_id
    node_id = job.target.node_id
    slug = target_slug(node_id)
    path = directory / f"{slug}.py"
    tests = job.kept_tests()
    if not tests:
        return path
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(assemble_module(tests), encoding="utf-8")
    entry = {"node_id": node_id, "ast_hash": job.target.ast_hash,
             "rule_hash": rule_hash(job.cards), "tests": [t.name for t in tests],
             "kinds": {t.name: t.kind for t in tests},
             "rule_ids": {t.name: t.rule_id for t in tests if t.pinned and t.rule_id},
             "run_id": run_id}
    with _LOCK:
        index = _read_index(directory)
        index[slug] = entry
        temp = directory / "index.tmp"
        temp.write_text(json.dumps(index, indent=2), encoding="utf-8")
        temp.replace(directory / "index.json")
        ledger.replace_suite_tests(
            workspace_id, node_id, ast_hash=entry["ast_hash"], rule_hash=entry["rule_hash"],
            kinds=entry["kinds"], file_path=str(path), run_id=run_id)
    return path


def rehash_suite(workspace_id: str, node_id: str, ast_hash: str, settings: Settings) -> None:
    """Record that the saved suite also holds for the function's new code."""
    directory = settings.workspace_dir / "suites" / workspace_id
    with _LOCK:
        index = _read_index(directory)
        entry = index.get(target_slug(node_id))
        if entry is None or entry["ast_hash"] == ast_hash:
            return
        entry["ast_hash"] = ast_hash
        temp = directory / "index.tmp"
        temp.write_text(json.dumps(index, indent=2), encoding="utf-8")
        temp.replace(directory / "index.json")
        ledger.set_suite_hash(workspace_id, node_id, ast_hash)


def suite_index(workspace_id: str, settings: Settings | None = None) -> dict:
    return _read_index((settings or get_settings()).workspace_dir / "suites" / workspace_id)


def load_suite(workspace_id: str, node_id: str,
               settings: Settings | None = None) -> tuple[str, dict] | None:
    """(module source, index entry) of the saved suite, if there is one."""
    directory = (settings or get_settings()).workspace_dir / "suites" / workspace_id
    entry = _read_index(directory).get(target_slug(node_id))
    path = directory / f"{target_slug(node_id)}.py"
    if entry is None or not path.exists():
        return None
    return path.read_text(encoding="utf-8"), entry
