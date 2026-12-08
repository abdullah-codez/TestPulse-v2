"""Score a snapshot run against a benchmark's seeded bugs.

    python evals/score.py --run <run_id> [--answer-key evals/shoplite_answer_key.json]

The run's app snapshot is copied per variant (as is, all bugs fixed, one bug fixed) and every
final test of the run is run against each copy with the local sandbox.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.db import Run, session_scope
from testpulse.generate.job import target_slug
from testpulse.generate.writer import assemble_module
from testpulse.kb.code_facts import derive_test_harness
from testpulse.kb.knowledge_base import KnowledgeBase
from testpulse.models import Candidate
from testpulse.prepare.setup_file import dummy_env, support_files
from testpulse.sandbox.runner import LocalSandbox
from testpulse.workspace_lock import WorkspaceBusy, workspace_lock

DEFAULT_KEY = Path(__file__).with_name("shoplite_answer_key.json")


@dataclass
class Module:
    file: str  # test file name
    source: str
    pinned: set[str]  # names of the bug-hunting tests in it


def collect_modules(run_dir: Path, suite_dir: Path, run_id: str) -> list[Module]:
    """The run's saved suites and its failing pinned tests."""
    modules: list[Module] = []
    index_path = suite_dir / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    for slug, entry in sorted(index.items()):
        if entry["run_id"] != run_id:  # left over from an earlier run
            continue
        source = (suite_dir / f"{slug}.py").read_text(encoding="utf-8")
        pinned = {name for name, kind in entry["kinds"].items() if kind == "bug_hunt"}
        modules.append(Module(f"test_{slug}.py", source, pinned))
    candidates = run_dir / "candidates.json"
    if candidates.exists():
        for raw in json.loads(candidates.read_text(encoding="utf-8")):
            candidate = Candidate.model_validate(raw)
            modules.append(Module(f"test_{target_slug(candidate.id)}.py",
                                  assemble_module([candidate.test]), {candidate.test.name}))
    return modules


def build_variants(app: Path, bugs: list[dict], work: Path) -> dict[str, Path]:
    """Copies of the app: buggy, fixed, and only_<id>_fixed for every bug."""
    wanted = {"buggy": [], "fixed": bugs, **{f"only_{b['id']}_fixed": [b] for b in bugs}}
    variants: dict[str, Path] = {}
    for name, fixes in wanted.items():
        copy = work / name
        shutil.copytree(app, copy)
        for bug in fixes:
            fix = bug["fix"]
            path = copy / fix["file"]
            text = path.read_text(encoding="utf-8")
            if fix["buggy"] not in text:
                raise SystemExit(f"{bug['id']}: the buggy text was not found in {fix['file']}")
            path.write_text(text.replace(fix["buggy"], fix["fixed"], 1), encoding="utf-8")
        variants[name] = copy
    return variants


def run_variants(variants: dict[str, Path], modules: list[Module], support: dict[str, str],
                 env: dict[str, str], settings: Settings) -> dict[str, dict[str, bool]]:
    """variant -> {"file::test": passed}."""
    passed: dict[str, dict[str, bool]] = {}
    for variant, app in variants.items():
        runner = LocalSandbox(settings)
        runner.start(app, support, env)
        try:
            passed[variant] = {}
            for module in modules:
                result = runner.run_tests({module.file: module.source}, purpose="score")
                for outcome in result.outcomes:
                    key = f"{module.file}::{outcome.name}"
                    passed[variant][key] = outcome.outcome == "passed"
        finally:
            runner.stop()
    return passed


def score(passed: dict[str, dict[str, bool]], modules: list[Module], bugs: list[dict]) -> dict:
    tests = sorted({key for results in passed.values() for key in results})
    pinned = {f"{m.file}::{name}" for m in modules for name in m.pinned}

    def ok(variant: str, test: str) -> bool:
        return passed[variant].get(test, False)

    rows, catching = [], set()
    for bug in bugs:
        by = [t for t in tests if not ok("buggy", t) and ok(f"only_{bug['id']}_fixed", t)]
        catching |= set(by)
        rows.append({"id": bug["id"], "title": bug.get("title", ""), "caught": bool(by),
                     "by_pinned": any(t in pinned for t in by), "tests": by})
    encodes = [t for t in tests if ok("buggy", t) and not ok("fixed", t)]
    return {
        "bugs": rows,
        "tests": len(tests),
        "pinned_tests": len(pinned & set(tests)),
        "caught": sum(r["caught"] for r in rows),
        "caught_by_pinned": sum(r["by_pinned"] for r in rows),
        "broken": [t for t in tests if not ok("fixed", t) and t not in catching],
        "encodes_bug_pinned": [t for t in encodes if t in pinned],
        "encodes_bug_protect": [t for t in encodes if t not in pinned],
    }


def precision(findings: list[dict], report: dict) -> dict:
    """tier -> [true findings, findings]. A finding is true when its pinned test catches a
    seeded bug. A real bug that is not in the answer key counts against precision."""
    catching = {test for bug in report["bugs"] for test in bug["tests"]}
    tiers: dict[str, list[int]] = {}
    for finding in findings:
        module = f"test_{target_slug('C-' + finding['id'].removeprefix('F-'))}.py::"
        true = any(test.startswith(module) for test in catching)
        for tier in (finding["tier"], "all"):
            counts = tiers.setdefault(tier, [0, 0])
            counts[0] += true
            counts[1] += 1
    return tiers


def to_markdown(report: dict, run_id: str) -> str:
    out = [f"# Score of run {run_id}", "", "| bug | caught | by a pinned test | tests |",
           "|---|---|---|---|"]
    for row in report["bugs"]:
        names = "<br>".join(row["tests"]) or "-"
        out.append(f"| {row['id']} | {'yes' if row['caught'] else 'no'} | "
                   f"{'yes' if row['by_pinned'] else 'no'} | {names} |")
    protect = report["tests"] - report["pinned_tests"]
    out += ["", f"Bugs caught: {report['caught']} of {len(report['bugs'])} "
                f"({report['caught_by_pinned']} by pinned tests).",
            f"Tests: {report['tests']} ({report['pinned_tests']} pinned, {protect} protect).",
            f"Broken tests: {len(report['broken'])}.",
            f"Tests that encode a bug: pinned {len(report['encodes_bug_pinned'])}, "
            f"protect {len(report['encodes_bug_protect'])}."]
    if report.get("precision"):
        out += ["", "| findings tier | true | all | precision |", "|---|---|---|---|"]
        for tier in ("confirmed", "high", "medium", "needs_decision", "all"):
            if tier in report["precision"]:
                true, total = report["precision"][tier]
                out.append(f"| {tier} | {true} | {total} | {true / total:.0%} |")
    for title, names in (("Broken", report["broken"]),
                         ("Pinned tests that encode a bug", report["encodes_bug_pinned"])):
        if names:
            out += ["", f"## {title}", *(f"- {n}" for n in names)]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="score")
    parser.add_argument("--run", required=True)
    parser.add_argument("--answer-key", type=Path, default=DEFAULT_KEY)
    args = parser.parse_args(argv)
    settings = get_settings()
    try:  # never alongside a run or the test suite on the same workspace (M4 ledger damage)
        with workspace_lock("score", settings):
            return _score(args, settings)
    except WorkspaceBusy as exc:
        raise SystemExit(f"error: {exc}") from None


def _score(args: argparse.Namespace, settings: Settings) -> int:
    key = json.loads(args.answer_key.read_text(encoding="utf-8"))
    ledger.run_cost(args.run)  # creates the ledger tables if needed
    with session_scope() as session:
        run = session.get(Run, args.run)
        if run is None:
            raise SystemExit(f"unknown run: {args.run}")
        workspace_id = run.workspace_id
    run_dir = settings.workspace_dir / "runs" / args.run
    modules = collect_modules(run_dir, settings.workspace_dir / "suites" / workspace_id, args.run)
    if not modules:
        raise SystemExit("the run has no tests to score")
    snapshot = run_dir / "snapshot"
    tp_setup = (settings.workspace_dir / "setup" / workspace_id / "tp_setup.py").read_text(
        encoding="utf-8")
    kb = KnowledgeBase(snapshot, kb_root=settings.kb_dir, qdrant_path=settings.qdrant_path,
                       workspace_id=workspace_id)
    env = dummy_env(derive_test_harness(kb.graph, snapshot))
    with tempfile.TemporaryDirectory(prefix="tp_score_") as work:
        variants = build_variants(snapshot, key["bugs"], Path(work))
        passed = run_variants(variants, modules, support_files(tp_setup), env, settings)
    report = score(passed, modules, key["bugs"])
    findings = run_dir / "findings.json"
    if findings.exists():
        report["precision"] = precision(json.loads(findings.read_text(encoding="utf-8")), report)
    markdown = to_markdown(report, args.run)
    (run_dir / "score.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (run_dir / "score.md").write_text(markdown, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
