"""The protect pipeline: draft, check, observe, rewrite, stabilise, cover, mutate, filter."""

from __future__ import annotations

import ast
import re

from testpulse.generate.checks import check_test, repo_modules
from testpulse.generate.job import STRUCTURAL, TargetJob, function_node, target_lines
from testpulse.generate.mutants import close_boundaries, mutant_loop
from testpulse.generate.observe import MAX_VALUE_CHARS, observe_calls, rewrite_observes
from testpulse.generate.writer import assemble_module, write_tests
from testpulse.hunt.pin import hunt_rules
from testpulse.llm.router import BudgetExceeded, LLMError
from testpulse.models import CoverageData, ExecOutcome, GeneratedTest, Obligation, RunResult

_SEEDS = [11, 22, 33]
_VERIFY_SEEDS = [None, 44]
_ERROR_LINES = 25
_NOT_PRIMITIVE = (
    "observe() got a value that is not a primitive: {value}. Observe a number, string, bool, "
    "None, list or dict instead, for example a field such as order.total_cents, "
    "resp.status_code or resp.json(), or [(item.id, item.quantity) for item in rows]")


def _run(job: TargetJob, tests: list[GeneratedTest], purpose: str, **kwargs) -> RunResult:
    name = f"test_{purpose.split(':')[0]}.py"
    return job.runner.run_tests({name: assemble_module(tests)}, purpose=purpose,
                                target=job.target.node_id, **kwargs)


# -- new tests ---------------------------------------------------------------

def _problem(test: GeneratedTest, outcome: ExecOutcome | None, result: RunResult) -> str | None:
    """Why an observe-run test cannot be used yet, as feedback for the Writer."""
    if outcome is None:
        return "the test did not run"
    if outcome.outcome == "passed":
        if test.name in result.observed_errors:
            return _NOT_PRIMITIVE.format(value=result.observed_errors[test.name][:120])
        values = result.observed.get(test.name, [])
        if any(len(v) > MAX_VALUE_CHARS for v in values):
            return "observed value too large; observe a smaller field"
        if len(values) != len(observe_calls(test.source)):
            return "every observe() must be a plain statement of the test body that runs once"
        return None
    message = "\n".join(outcome.message.splitlines()[:_ERROR_LINES])
    if outcome.failure_kind == "exception_in_target":
        return (f"the target raised {message} (at {outcome.location}); if this is expected "
                "behaviour, use pytest.raises; otherwise use valid inputs")
    if outcome.failure_kind == "assertion":
        return f"an assertion you typed failed; use observe() instead. {message}"
    if outcome.failure_kind in ("collection_error", "setup_error"):
        tail = "\n".join(result.log_tail.splitlines()[-_ERROR_LINES:])
        return f"{outcome.failure_kind}: {message}\n{tail}"
    return f"{outcome.failure_kind or outcome.outcome}: {message}"


def _observe(job: TargetJob, tests: list[GeneratedTest],
             purpose: str) -> tuple[list[GeneratedTest], list[tuple[GeneratedTest, str]]]:
    """(tests whose values were recorded, tests to fix with the reason)."""
    if not tests:
        return [], []
    job.save_work(f"observe_{purpose}", assemble_module(tests))
    result = _run(job, tests, f"observe:{purpose}", observe=True)
    outcomes = {o.name: o for o in result.outcomes}
    ready: list[GeneratedTest] = []
    broken: list[tuple[GeneratedTest, str]] = []
    for test in tests:
        problem = _problem(test, outcomes.get(test.name), result)
        if problem is None:
            ready.append(test.model_copy(update={"observed": result.observed.get(test.name, [])}))
        else:
            broken.append((test, problem))
    return ready, broken


def _check(job: TargetJob, tests: list[GeneratedTest],
           modules: set[str]) -> tuple[list[GeneratedTest], list[tuple[GeneratedTest, str]]]:
    ok: list[GeneratedTest] = []
    rejected: list[tuple[GeneratedTest, str]] = []
    for test in tests:
        reason = check_test(test, job.target, modules)
        if reason:
            rejected.append((test, reason))
        else:
            ok.append(test)
    return ok, rejected


def _ask_fix(job: TargetJob,
             broken: list[tuple[GeneratedTest, str]]) -> tuple[list[GeneratedTest],
                                                               BudgetExceeded | None]:
    """The Writer's new versions of the broken tests, matched by name."""
    header = "\n".join(dict.fromkeys(i for t, _ in broken for i in t.imports))
    parts = [f"Their imports and helpers:\n{header}"]
    parts += [f"### {t.name}\n{t.source}\nERROR: {why}" for t, why in broken]
    try:
        returned = write_tests(job, "fix", "\n\n".join(parts))
    except BudgetExceeded as exc:  # finish what is ready, then stop
        return [], exc
    except LLMError as exc:
        job.notes.append(f"fix round stopped: {str(exc)[:200]}")
        return [], None
    originals = {t.name: t for t, _ in broken}
    fixed = []
    for test in returned:
        original = originals.pop(test.name, None)
        if original is not None:
            if not test.obligations:
                test = test.model_copy(update={"obligations": original.obligations})
            fixed.append(test)
    return fixed, None


def _not_returned(broken: list[tuple[GeneratedTest, str]],
                  fixed: list[GeneratedTest]) -> list[tuple[GeneratedTest, str]]:
    names = {t.name for t in fixed}
    return [(t, why) for t, why in broken if t.name not in names]


def _stable(job: TargetJob, tests: list[GeneratedTest], purpose: str) -> list[GeneratedTest]:
    """Rewrite observe() into asserts and keep what passes in every random order."""
    rewritten: list[GeneratedTest] = []
    for test in tests:
        try:
            source = rewrite_observes(test, test.observed)
        except ValueError as exc:
            job.notes.append(f"dropped {test.name}: {exc}")
            continue
        rewritten.append(test.model_copy(update={"source": source}))
    if not rewritten:
        return []
    suite = [*job.kept_tests(), *rewritten]
    job.save_work(f"stability_{purpose}", assemble_module(suite))
    flaky: dict[str, str] = {}
    for seed in _SEEDS[: job.profile.stability_runs]:
        result = _run(job, suite, "stability", seed=seed)
        failed = {o.name: o.message for o in result.outcomes if o.outcome != "passed"}
        if failed.keys() & set(job.kept):
            job.notes.append(f"{purpose}: new tests broke test isolation; dropped "
                             f"{', '.join(t.name for t in rewritten)}")
            return []
        flaky.update(failed)
    for name, message in flaky.items():
        job.notes.append(f"dropped {name}: flaky ({message[:200]})")
    return [t for t in rewritten if t.name not in flaky]


def process_new_tests(job: TargetJob, tests: list[GeneratedTest], purpose: str) -> list[str]:
    """Check 0 -> observe-run -> fix-setup loop -> rewrite -> stability runs.

    Adds survivors to job.tests and job.kept; returns their names.
    """
    if any(t.pinned for t in tests):
        raise ValueError("a pinned test is never processed or edited again")
    modules = repo_modules(job.snapshot_dir)
    exhausted: BudgetExceeded | None = None

    accepted, rejected = _check(job, tests, modules)
    if rejected:
        fixed, exhausted = _ask_fix(job, rejected)
        again, still = _check(job, fixed, modules)
        accepted += again
        for test, why in [*still, *_not_returned(rejected, fixed)]:
            job.notes.append(f"dropped {test.name}: {why}")

    ready, broken = _observe(job, accepted, purpose)
    for _ in range(job.profile.fix_setup_rounds):
        if not broken or exhausted:
            break
        fixed, exhausted = _ask_fix(job, broken)
        checked, rejected = _check(job, fixed, modules)
        more, still = _observe(job, checked, purpose)
        ready += more
        broken = [*still, *rejected, *_not_returned(broken, fixed)]
    for test, why in broken:
        if why.startswith("the target raised"):
            job.notes.append(f"target raised with inputs from {test.name}: {why.split('; if')[0]}")
        else:
            job.notes.append(f"dropped {test.name}: {why.splitlines()[0][:300]}")

    survivors = _stable(job, ready, purpose)
    for test in survivors:
        job.tests[test.name] = test
        job.kept.append(test.name)
    if exhausted:
        raise exhausted
    return [t.name for t in survivors]


# -- coverage and closure ----------------------------------------------------

def measure(job: TargetJob) -> None:
    """Run the kept tests once, in order, with coverage of the target file."""
    if job.coverage is not None and job.measured == job.kept:
        return  # nothing changed since the last run
    job.measured = list(job.kept)
    empty = CoverageData(lines_by_test={}, executed_lines=[], executed_arcs=[])
    if not job.kept:
        job.coverage = empty
        return
    result = _run(job, job.kept_tests(), "coverage", coverage_file=job.target.file)
    job.coverage = result.coverage or empty


def _covering(job: TargetJob, line: int) -> list[str]:
    return [n for n in job.kept if line in job.coverage.lines_by_test.get(n, [])]


def _branch_closers(job: TargetJob, node: ast.If | ast.While, side: str) -> list[str] | None:
    """Tests that took this side, or None when no kept test did."""
    executed = set(job.coverage.executed_lines)
    body = node.body[0].lineno
    if body == node.lineno:
        return None  # a branch written on one line cannot be told apart by lines
    if side == "true":
        return _covering(job, body) if body in executed else None
    if node.orelse:
        other = node.orelse[0].lineno
        return _covering(job, other) if other in executed else None
    if not any(a == node.lineno and b != body for a, b in job.coverage.executed_arcs):
        return None
    skipped = [n for n in _covering(job, node.lineno) if n not in _covering(job, body)]
    return skipped or _covering(job, node.lineno)  # in a loop one test can take both sides


def _checks_for(source: str, exception: str) -> bool:
    name, _, code = exception.partition(":")
    short = name.split(".")[-1]
    raises = bool(re.search(rf"raises\(\s*\(?\s*(?:[\w.]+\.)?{re.escape(short)}\b", source))
    if short == "HTTPException":
        status = code or r"[45]\d\d"
        return raises or bool(re.search(rf"status_code\s*==\s*{status}\b", source))
    return raises


def _raise_closers(job: TargetJob, o: Obligation) -> list[str] | None:
    names = [n for n in _covering(job, o.line) if o.id in job.tests[n].obligations
             and _checks_for(job.tests[n].source, o.exception or "")]
    return names or None


def close_obligations(job: TargetJob) -> None:
    """Branch and raise items, from the coverage of the kept tests."""
    branches = {n.lineno: n for n in ast.walk(function_node(job))
                if isinstance(n, ast.If | ast.While)}
    for o in job.obligations.values():
        if o.kind == "branch" and o.line in branches:
            names = _branch_closers(job, branches[o.line], o.side or "true")
        elif o.kind == "raise":
            names = _raise_closers(job, o)
        else:
            continue
        if names is not None:
            o.status, o.reason = "closed", None
            o.test_names = sorted({*o.test_names, *names})


def coverage_loop(job: TargetJob) -> None:
    lines = target_lines(job)
    source = job.file_source.splitlines()
    for _ in range(job.profile.coverage_rounds):
        executed = set(job.coverage.executed_lines) & lines
        missing = sorted(lines - executed)
        branches = [o for o in job.obligations.values()
                    if o.kind == "branch" and o.status == "open"]
        if not missing and not branches:
            break
        job.check_deadline()
        text = "\n".join(f"{n:>4}| {source[n - 1]}" for n in missing) or "(all lines ran)"
        if branches:
            text += "\nChecklist items still open:\n" + _items(branches)
        try:
            tests = write_tests(job, "coverage", text)
        except LLMError as exc:
            job.notes.append(f"coverage round stopped: {str(exc)[:200]}")
            break
        process_new_tests(job, tests, "coverage")
        measure(job)
        close_obligations(job)
        if not (set(job.coverage.executed_lines) & lines) - executed:
            break


# -- filter ------------------------------------------------------------------

def _settle(job: TargetJob) -> None:
    """Final checklist state, from the final kept tests only."""
    for o in job.obligations.values():
        if o.kind in STRUCTURAL:
            o.status, o.reason, o.test_names = "open", None, []
    close_obligations(job)
    close_boundaries(job)
    for o in job.obligations.values():
        if (o.kind == "rule" and o.status == "closed"
                and not set(o.test_names) & set(job.kept)):
            o.status, o.reason = "open", "its pinned test failed in the saved suite"
        if o.status == "open" and o.kind == "branch":
            o.reason = "no kept test took this side"
        elif o.status == "open" and o.kind == "raise":
            o.reason = "no kept test tagged with it reaches the raise and checks for it"


def _verify_kept(job: TargetJob) -> None:
    """The suite that is saved must pass by itself: drop anything that needed a removed test."""
    for _ in range(3):
        failed: set[str] = set()
        for seed in _VERIFY_SEEDS:
            if job.kept:
                result = _run(job, job.kept_tests(), "stability", seed=seed)
                failed |= {o.name for o in result.outcomes if o.outcome != "passed"}
        if not failed:
            return
        job.notes.append(f"dropped after filtering (failed on its own): {', '.join(sorted(failed))}")
        job.kept = [n for n in job.kept if n not in failed]


def _rule_input(test: GeneratedTest) -> bool:
    """A pinned rule test, or the record of today's value at a disputed rule's inputs."""
    return test.pinned or test.rule_id is not None


def contribution_filter(job: TargetJob) -> None:
    """Keep a test only if it adds a line, a kill or a checklist item; rule inputs stay."""
    measure(job)
    close_obligations(job)
    close_boundaries(job)
    lines = target_lines(job)
    features: dict[str, set] = {}
    for name in job.kept:
        features[name] = (
            {("L", n) for n in job.coverage.lines_by_test.get(name, []) if n in lines}
            | {("K", m.id) for m in job.mutants if name in m.killed_by}
            | {("O", o.id) for o in job.obligations.values() if name in o.test_names})
    chosen: set[str] = set()
    covered: set = set()
    for name in sorted(job.kept, key=lambda n: (-len(features[n]), n)):
        if _rule_input(job.tests[name]) or features[name] - covered:
            chosen.add(name)
            covered |= features[name]
    removed = len(job.kept) - len(chosen)
    job.notes.append(f"contribution filter removed {removed} of {len(job.kept)} tests")
    job.kept = [n for n in job.kept if n in chosen]
    if removed or any(_rule_input(job.tests[n]) for n in job.kept):
        _verify_kept(job)
    _kills_by_kept(job)
    measure(job)
    _settle(job)


def _kills_by_kept(job: TargetJob) -> None:
    """Credit kills only to saved tests: a mutant whose killers were all dropped survives the
    saved suite (every covering test ran against it, so no other kept test failed)."""
    kept = set(job.kept)
    for m in job.mutants:
        if m.status != "killed":
            continue
        m.killed_by = [t for t in m.killed_by if t in kept]
        if not m.killed_by:
            m.status = "survived"
            job.notes.append(f"mutant {m.id}: its killing tests were dropped; counted as survived")


def _items(obligations: list[Obligation]) -> str:
    return "\n".join(f"{o.id} {o.kind}: {o.detail.removeprefix(o.kind + ' ')}"
                     for o in obligations)


def _draft(job: TargetJob, text: str) -> list[GeneratedTest]:
    """The first Writer call, tried twice: without a draft the target has nothing to build on.
    A failed call and a module with no usable test (it did not parse) both earn the second try;
    the retry's text differs, so a cached reply is not replayed. If both fail, the coverage
    loop still asks for tests of the lines that never ran."""
    task = text
    for attempt in (1, 2):
        try:
            tests = write_tests(job, "draft", task)
        except LLMError as exc:
            job.notes.append(f"draft call {attempt} failed: {str(exc)[:200]}")
            continue
        if tests:
            return tests
        job.notes.append(f"draft call {attempt} gave no test")
        task = (text + "\n\nYour previous answer had no test function that could be read. "
                "Write the complete test module again as one python code block.")
    return []


def protect_target(job: TargetJob) -> None:
    items = [o for o in job.obligations.values() if o.kind in STRUCTURAL]
    text = _items(items) or "(none: cover the normal behaviour and the edge inputs of the target)"
    process_new_tests(job, _draft(job, text), "draft")
    job.check_deadline()
    measure(job)
    close_obligations(job)
    coverage_loop(job)
    job.check_deadline()
    mutant_loop(job)
    hunt_rules(job)
    contribution_filter(job)
