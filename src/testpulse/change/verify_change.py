"""The plain steps of `verify_change`: export, diff, replay the saved tests, read the intent."""

from __future__ import annotations

import ast
import difflib
import fnmatch
import io
import re
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from testpulse.generate.observe import unrewrite_asserts
from testpulse.generate.writer import assemble_module, parse_module
from testpulse.kb.code_facts import module_imports, referenced_names
from testpulse.kb.graph.queries import behavioural_predecessors, behavioural_successors
from testpulse.kb.knowledge_base import KnowledgeBase
from testpulse.llm.prompts import render
from testpulse.llm.router import BudgetExceeded, LLMError, LLMRouter
from testpulse.models import ChangeVerdict, ExecOutcome, GeneratedTest, RuleCard
from testpulse.prepare.snapshot import _IGNORE_PATTERNS
from testpulse.sandbox.runner import SandboxRunner

WORKTREE = "WORKTREE"
_BROKEN = ("setup_error", "collection_error", "timeout")
_MAX_DIFF_CHARS = 10_000
_MAX_VALUE_CHARS = 400


class ChangeError(RuntimeError):
    pass


class ChangeVerdictDraft(BaseModel):
    test_name: str
    verdict: Literal["intended", "regression", "unclear"]
    reason: str


class ChangeReaderOut(BaseModel):
    verdicts: list[ChangeVerdictDraft]


# -- exporting ----------------------------------------------------------------

def _git(repo: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ChangeError(f"git could not run: {exc}") from exc
    if proc.returncode != 0:
        raise ChangeError(f"git {args[0]} failed: "
                          f"{proc.stderr.decode(errors='replace').strip()[:300]}")
    return proc.stdout


def resolve_ref(repo: Path, ref: str) -> str:
    """The commit a ref names (never read as a git option)."""
    return _git(repo, "rev-parse", "--verify", "--end-of-options",
                f"{ref}^{{commit}}").decode().strip()


def export_ref(repo: Path, ref: str, dest: Path) -> Path:
    """The files of `ref` under `repo`, without secrets, databases or environments."""
    data = _git(repo, "archive", "--format=tar", resolve_ref(repo, ref))
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = [m for m in tar.getmembers()
                   if not any(fnmatch.fnmatch(part, pattern)
                              for part in m.name.split("/") for pattern in _IGNORE_PATTERNS)]
        tar.extractall(dest, members=members, filter="data")
    return dest


# -- diff ---------------------------------------------------------------------

def _source(root: Path, rel: str) -> str:
    try:
        return (root / rel).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _definitions(source: str) -> dict[str, str]:
    """Module-level assignments and class fields: name -> a fingerprint without comments.
    Methods are graph nodes with their own hashes, so they are left out."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            fields = [n for n in node.body
                      if not isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
            found[node.name] = "".join(map(ast.dump, [*node.bases, *fields]))
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and node.value is not None:
                    found[target.id] = found.get(target.id, "") + ast.dump(node.value)
    return found


def _changed_names(base_dir: Path, head_dir: Path, files: list[str]) -> set[tuple[str, str]]:
    """(file, name) of every module-level value or class that differs."""
    changed = set()
    for rel in files:
        before, after = _definitions(_source(base_dir, rel)), _definitions(_source(head_dir, rel))
        changed |= {(rel, n) for n in before.keys() | after.keys() if before.get(n) != after.get(n)}
    return changed


def _is_function(attrs: dict) -> bool:
    return attrs.get("node_type") in ("function", "method") and not attrs.get("is_test")


def _reads(kb: KnowledgeBase, root: Path, node_id: str,
           changed: set[tuple[str, str]]) -> bool:
    """The function uses a changed module-level value, here or through an import."""
    attrs = kb.graph.nodes[node_id]
    rel = str(attrs.get("source_file") or "")
    source = _source(root, rel)
    lines = source.splitlines()[int(attrs.get("line_start") or 1) - 1 :
                                int(attrs.get("line_end") or 0)]
    names = referenced_names("\n".join(lines))
    imports = module_imports(source)
    modules = {str(a["module_path"]): str(a.get("source_file")) for _, a in kb.graph.nodes(data=True)
               if a.get("node_type") == "file" and a.get("module_path")}
    for name in names:
        if (rel, name) in changed:
            return True
        if name in imports:
            module, original, _ = imports[name]
            if (modules.get(module), original) in changed:
                return True
    return False


def changed_nodes(base_kb: KnowledgeBase, base_dir: Path, head_kb: KnowledgeBase,
                  head_dir: Path) -> tuple[list[str], list[str], list[str]]:
    """(changed or added in head, their direct callers, removed). A function changed when its
    body did, or when a module-level value or class it reads did."""
    base, head = base_kb.graph, head_kb.graph
    functions = [n for n, a in head.nodes(data=True) if _is_function(a)]
    py_files = sorted({str(a.get("source_file")) for _, a in head.nodes(data=True)
                       if a.get("node_type") == "file" and str(a.get("source_file")).endswith(".py")
                       and not a.get("is_test")})
    names = _changed_names(base_dir, head_dir, py_files)
    changed = sorted(n for n in functions
                     if n not in base or base_kb.hashes.get(n) != head_kb.hashes.get(n)
                     or (names and _reads(head_kb, head_dir, n, names)))
    affected = sorted({c for n in changed for c in behavioural_predecessors(head, n)
                       if c in head and _is_function(head.nodes[c])} - set(changed))
    removed = sorted(n for n, a in base.nodes(data=True) if _is_function(a) and n not in head)
    return changed, affected, removed


def file_diffs(base_dir: Path, head_dir: Path) -> dict[str, str]:
    """Unified diffs of the Python and Markdown files that differ."""
    files = {p.relative_to(root).as_posix() for root in (base_dir, head_dir)
             for pattern in ("*.py", "*.md") for p in root.rglob(pattern)}
    diffs = {}
    for rel in sorted(files):
        before = _source(base_dir, rel).splitlines()
        after = _source(head_dir, rel).splitlines()
        if before != after:
            diffs[rel] = "\n".join(difflib.unified_diff(before, after, f"base/{rel}",
                                                        f"head/{rel}", lineterm=""))
    return diffs


# -- replay -------------------------------------------------------------------

@dataclass
class Replay:
    changes: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    rule_tests: list[GeneratedTest] = field(default_factory=list)  # pinned, still passing
    unaccepted: list[dict] = field(default_factory=list)  # fails on base and on head
    all_pass: bool = False  # the saved suite holds for head as it is


_RULE_COMMENT = re.compile(r"#\s*Rule (R-[0-9a-f]+-\d+)")


def _suite_tests(source: str, entry: dict, node_id: str) -> dict[str, GeneratedTest]:
    """The saved tests, with their kind and (for rule tests) the rule they check: from the
    index, or from the `# Rule <id>` line a pinned test carries."""
    _, tests = parse_module(source, node_id)
    kinds, rules = entry.get("kinds", {}), entry.get("rule_ids", {})
    out = {}
    for t in tests:
        pinned = kinds.get(t.name) == "bug_hunt"
        found = _RULE_COMMENT.search(t.source) if pinned else None
        out[t.name] = t.model_copy(update={
            "kind": kinds.get(t.name, "protect"), "pinned": pinned,
            "rule_id": rules.get(t.name) or (found.group(1) if found else None)})
    return out


def _short(text: str) -> str:
    return " ".join(text.split())[:_MAX_VALUE_CHARS]


def _run(runner: SandboxRunner, source: str, node_id: str, purpose: str,
         **kwargs) -> tuple[dict[str, ExecOutcome], object]:
    result = runner.run_tests({"test_replay.py": source}, purpose=purpose, target=node_id, **kwargs)
    return {o.name: o for o in result.outcomes}, result


def _new_values(runner: SandboxRunner, node_id: str, tests: list[GeneratedTest]) -> dict[str, tuple]:
    """name -> (expression, old, new) read by observing the protect tests on head."""
    rewritten, pairs = [], {}
    for test in tests:
        source, found = unrewrite_asserts(test)
        pairs[test.name] = found
        rewritten.append(test.model_copy(update={"source": source}))
    if not rewritten:
        return {}
    _, result = _run(runner, assemble_module(rewritten), node_id, "replay_observe", observe=True)
    out = {}
    for name, found in pairs.items():
        values = result.observed.get(name, [])
        differing = [(expr, old, new) for (expr, old), new in zip(found, values, strict=False)
                     if ast.dump(ast.parse(old, mode="eval")) != _dump(new)]
        if differing:
            out[name] = tuple("; ".join(_short(item[i]) for item in differing) for i in range(3))
    return out


def _dump(value: str) -> str:
    try:
        return ast.dump(ast.parse(value, mode="eval"))
    except SyntaxError:
        return value


def replay_suite(base: SandboxRunner, head: SandboxRunner, node_id: str, source: str,
                 entry: dict) -> Replay:
    """Run the saved suite on both copies. A behaviour change is a test that passes on base
    and fails on head."""
    out = Replay()
    tests = _suite_tests(source, entry, node_id)
    on_head, head_result = _run(head, source, node_id, "replay_head")
    out.all_pass = bool(on_head) and all(o.outcome == "passed" for o in on_head.values())
    out.rule_tests = [t for n, t in tests.items()
                      if t.pinned and n in on_head and on_head[n].outcome == "passed"]
    if out.all_pass:
        return out
    on_base, _ = _run(base, source, node_id, "replay_base")
    failing = []
    for name, outcome in on_head.items():
        if outcome.outcome == "passed" or name not in tests:
            continue
        before = on_base.get(name)
        if before is None or before.outcome != "passed":
            # the saved suite holds the behaviour last accepted; base already differs from it
            # (a regression reported earlier and not fixed, or code changed outside TestPulse)
            out.unaccepted.append({
                "target": node_id, "test_name": name, "rule_test": tests[name].pinned,
                "on_base": "missing" if before is None else _outcome_text(before),
                "on_head": _outcome_text(outcome)})
        elif outcome.failure_kind in _BROKEN:
            out.notes.append(f"{node_id}: suite broken on head ({name}: {outcome.failure_kind}: "
                             f"{_short(outcome.message)})")
        else:
            failing.append((tests[name], outcome))
    observed = _new_values(head, node_id, [t for t, o in failing
                                           if not t.pinned and o.failure_kind == "assertion"])
    for test, outcome in failing:
        if test.name in observed:
            expression, old, new = observed[test.name]
        else:  # a rule test (never edited), or the code now raises: read the failure itself
            expression, old = _failed_assert(test, outcome)
            first = (outcome.message.splitlines() or [""])[0]
            if outcome.failure_kind == "assertion" and first.startswith("assert "):
                new = first.removeprefix("assert ").rsplit(" == ", 1)[0]
            else:
                new = f"{outcome.failure_kind}: {first}"
        out.changes.append({"target": node_id, "test_name": test.name, "expression": expression,
                            "old_value": old, "new_value": _short(new),
                            "rule_test": test.pinned})
    return out


def _outcome_text(outcome: ExecOutcome) -> str:
    first = (outcome.message or "").strip().splitlines()
    return _short(f"{outcome.failure_kind or outcome.outcome}: {first[0] if first else ''}")


def _failed_assert(test: GeneratedTest, outcome: ExecOutcome) -> tuple[str, str]:
    """(expression, expected value) of the test's last comparison, for the change reader."""
    asserts = [n for n in ast.walk(ast.parse(test.source))
               if isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare)]
    if outcome.failure_kind != "assertion" or not asserts:
        return test.name, "passed"
    last = max(asserts, key=lambda n: n.lineno).test
    return ast.unparse(last.left), _short(ast.unparse(last.comparators[0]))


# -- intent -------------------------------------------------------------------

def reader_inputs(graph, node_id: str, changed: list[str], diffs: dict[str, str],
                  cards: dict[str, list[RuleCard]]) -> tuple[str, list[RuleCard]]:
    """The diff hunks and rules that concern a target: its own and its changed callees'."""
    related = [node_id]
    if node_id in graph:
        related += [n for n in behavioural_successors(graph, node_id) if n in changed]
    files = {str(graph.nodes[n].get("source_file")) for n in related if n in graph}
    chosen = [d for f, d in diffs.items() if f in files] or list(diffs.values())
    rules = {c.rule_id: c for n in related for c in cards.get(n, [])}
    return "\n".join(chosen)[:_MAX_DIFF_CHARS], list(rules.values())


def read_intent(router: LLMRouter, task_statement: str, node_id: str, changes: list[dict],
                diff: str, rules: list[RuleCard]) -> list[ChangeVerdict]:
    """One change_reader call for a target's behaviour changes. No answer means unclear."""
    listed = "\n".join(
        f"- test_name: {c['test_name']}\n  asserts: {c['expression']}\n"
        f"  before: {c['old_value']}\n  after: {c['new_value']}"
        + ("\n  (this test checks a documented rule)" if c["rule_test"] else "")
        for c in changes)
    user = "\n\n".join([
        f"TARGET: {node_id}", f"DIFF:\n{diff or '(none)'}",
        "RULES:\n" + ("\n".join(f"{c.rule_id}: {c.quote}" for c in rules) or "(none)"),
        f"CHANGES:\n{listed}"])
    messages = [{"role": "system",
                 "content": render("change_reader", task_statement=task_statement)},
                {"role": "user", "content": user}]
    try:
        out = router.complete_structured("change_reader", messages, ChangeReaderOut)
        answers = {v.test_name: v for v in out.verdicts}
        missing = "the change reader gave no verdict"
    except (LLMError, BudgetExceeded) as exc:
        answers, missing = {}, f"the change reader failed: {str(exc)[:200]}"
    return [ChangeVerdict(
        target=node_id, test_name=c["test_name"], old_value=c["old_value"],
        new_value=c["new_value"],
        verdict=answers[c["test_name"]].verdict if c["test_name"] in answers else "unclear",
        reason=answers[c["test_name"]].reason if c["test_name"] in answers else missing)
        for c in changes]
