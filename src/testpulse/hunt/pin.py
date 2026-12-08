"""Pass-then-pin: a passing twin records today's value, the oracle's value is pinned into it."""

from __future__ import annotations

import ast
import contextlib
import math
from typing import Any

from testpulse.generate.checks import check_test, repo_modules
from testpulse.generate.job import TargetJob, target_slug
from testpulse.generate.observe import MAX_VALUE_CHARS, is_observe, observe_calls, rewrite_observes
from testpulse.generate.writer import assemble_module, rename, write_tests
from testpulse.hunt.oracle import OracleOut, ask_oracle, oracle_input_for
from testpulse.llm.router import LLMError
from testpulse.models import Candidate, GeneratedTest, Obligation, RuleCard, RunResult

_SEEDS = [11, 22, 33]
_PIN_SEEDS = [11, 22]
_ERROR_LINES = 25
_MARKER = "@pytest.mark.tp_bug_hunt"
_NO_VALUE = object()


def _run(job: TargetJob, test: GeneratedTest, purpose: str, **kwargs) -> RunResult:
    return job.runner.run_tests({f"test_{purpose}.py": assemble_module([test])}, purpose=purpose,
                                target=job.target.node_id, **kwargs)


def _task_text(job: TargetJob, ob: Obligation, rule: RuleCard) -> str:
    lines = [f"Obligation id: {ob.id}", f"Rule {rule.rule_id}: {rule.statement}",
             f'Quote: "{rule.quote}"']
    if ob.example_index is not None:
        example = rule.examples[ob.example_index]
        lines.append(f"Example to use: {example.input} -> {example.output}")
    return "\n".join(lines)


def _as_twin(test: GeneratedTest, ob: Obligation) -> GeneratedTest:
    return test.model_copy(update={
        "kind": "bug_hunt", "rule_id": ob.rule_id, "obligations": [ob.id],
        "source": test.source if _MARKER in test.source else f"{_MARKER}\n{test.source}"})


def _discards_changes(function: ast.FunctionDef, target: str) -> str | None:
    """A unit twin that reloads state after the call, before writing it, reads the old values
    and makes a broken rule look kept."""
    calls = sorted((n for n in ast.walk(function) if isinstance(n, ast.Call)),
                   key=lambda n: (n.lineno, n.col_offset))
    names = [(n.lineno, ast.unparse(n.func).split(".")[-1]) for n in calls]
    called = next((line for line, name in names if name == target), None)
    if called is None:
        return None
    written = False
    for line, name in names:
        if line <= called:
            continue
        written = written or name in ("flush", "commit")
        if name == "rollback" or (name in ("refresh", "expire", "expire_all") and not written):
            return (f"{name}() after calling the target throws away changes it has not "
                    "committed; remove it and read the objects directly")
    return None


_RELOADS = ("refresh", "expire", "expire_all")


def drop_reloads(source: str, target: str) -> str:
    """Turn refresh()/expire() statements after the target call (and before any flush or commit)
    into `pass`: reading the objects directly then sees what the target changed. The twin is
    not pinned yet, so it may still be changed."""
    function = next((n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)), None)
    if function is None:
        return source
    calls = sorted((n for n in ast.walk(function) if isinstance(n, ast.Call)),
                   key=lambda n: (n.lineno, n.col_offset))
    called = next((n.lineno for n in calls if ast.unparse(n.func).split(".")[-1] == target), None)
    if called is None:
        return source
    written = min((n.lineno for n in calls if n.lineno > called
                   and ast.unparse(n.func).split(".")[-1] in ("flush", "commit")), default=None)
    lines = source.split("\n")
    for node in ast.walk(function):
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and ast.unparse(node.value.func).split(".")[-1] in _RELOADS):
            continue
        if node.lineno <= called or (written is not None and node.lineno > written):
            continue
        indent = lines[node.lineno - 1][: node.col_offset]
        lines[node.lineno - 1] = f"{indent}pass"
        for n in range(node.lineno, node.end_lineno or node.lineno):
            lines[n] = ""
    return "\n".join(lines)


def _check_twin(job: TargetJob, twin: GeneratedTest) -> str | None:
    reason = check_test(twin, job.target, repo_modules(job.snapshot_dir))
    if reason:
        return reason
    function = next(n for n in ast.parse(twin.source).body if isinstance(n, ast.FunctionDef))
    last = function.body[-1]
    if (sum(is_observe(n) for n in ast.walk(function)) != 1
            or len(observe_calls(twin.source)) != 1
            or not (isinstance(last, ast.Expr) and is_observe(last.value))):
        return "the test must have exactly one observe(), as its last statement"
    if any(isinstance(n, ast.Assert) for n in ast.walk(function)):
        return ("the test must not assert anything (no status checks either); its only check is "
                "the final observe()")
    if job.target.scope == "unit" and not _commits(job):
        return _discards_changes(function, job.target.node_id.split("::")[-1].split("@")[0])
    return None


def _commits(job: TargetJob) -> bool:
    """The target commits its own changes, so reading them back after the call is safe."""
    lines = job.file_source.splitlines()[job.target.start_line - 1 : job.target.end_line]
    return any(".commit(" in line for line in lines)


def _observed(job: TargetJob, twin: GeneratedTest,
              seed: int | None = None) -> tuple[str | None, str]:
    """(recorded repr, "") or (None, why the twin cannot be used)."""
    result = _run(job, twin, "twin", observe=True, seed=seed)
    outcome = next((o for o in result.outcomes if o.name == twin.name), None)
    if outcome is None:
        return None, "the test did not run\n" + result.log_tail[-1500:]
    if outcome.outcome != "passed":
        message = "\n".join(outcome.message.splitlines()[:_ERROR_LINES])
        if outcome.failure_kind == "exception_in_target":
            return None, (f"the target raised {message} (at {outcome.location}); if raising is "
                          "the behaviour the rule is about, observe it with the _outcome helper; "
                          "otherwise use valid inputs")
        if outcome.failure_kind in ("collection_error", "setup_error"):
            message += "\n" + "\n".join(result.log_tail.splitlines()[-_ERROR_LINES:])
        return None, f"{outcome.failure_kind or outcome.outcome}: {message}"
    values = result.observed.get(twin.name, [])
    if twin.name in result.observed_errors:
        return None, ("observe() got a value that is not a primitive: "
                      f"{result.observed_errors[twin.name][:120]}; observe a number, string, bool, "
                      "None, list or dict")
    if len(values) != 1:
        return None, "observe() must run exactly once"
    if len(values[0]) > MAX_VALUE_CHARS:
        return None, "observed value too large; observe a smaller field"
    return values[0], ""


def _pick(job: TargetJob, tests: list[GeneratedTest],
          ob: Obligation) -> tuple[GeneratedTest | None, str]:
    """The first returned test that passes the twin checks, else the first with its problem."""
    twins = [_as_twin(rename(t, set(job.tests)), ob) for t in tests]
    if job.target.scope == "unit" and not _commits(job):
        label = job.target.node_id.split("::")[-1].split("@")[0]
        twins = [t.model_copy(update={"source": drop_reloads(t.source, label)}) for t in twins]
    if not twins:
        return None, "the Writer returned no test"
    problems = [_check_twin(job, t) for t in twins]
    for twin, problem in zip(twins, problems, strict=True):
        if problem is None:
            return twin, ""
    return twins[0], problems[0] or ""


def _infeasible(ob: Obligation, reason: str) -> None:
    ob.status, ob.reason = "infeasible", " ".join(reason.split())[:400]


def make_twin(job: TargetJob, ob: Obligation) -> GeneratedTest | None:
    """A stable test that reaches the rule's behaviour and observes it; one fix round."""
    rule = next(c for c in job.cards if c.rule_id == ob.rule_id)
    task = _task_text(job, ob, rule)
    twin, why = _pick(job, write_tests(job, "twin", task), ob)
    value = None
    if twin is not None and not why:
        value, why = _observed(job, twin)
    if value is None:  # one fix round
        broken = "" if twin is None else f"\n\n{chr(10).join(twin.imports)}\n\n{twin.source}"
        text = (f"{task}\nThe test must end with exactly one observe(...) of the value the rule is "
                f"about and contain no assert; you may change what it observes if the error "
                f"requires it.{broken}\nERROR: {why}")
        fixed, fixed_why = _pick(job, write_tests(job, "fix", text), ob)
        if fixed is not None:
            twin, why = fixed, fixed_why
            if not why:
                value, why = _observed(job, twin)
    if value is None:
        _infeasible(ob, why)
        return None
    for seed in _SEEDS[: job.profile.stability_runs]:
        again, why = _observed(job, twin, seed=seed)
        if again != value:
            _infeasible(ob, f"twin is flaky: {why or f'observed {value} then {again}'}")
            return None
    return twin.model_copy(update={"observed": [value]})


def _align(expected: Any, observed: Any) -> Any:
    """Give a JSON value the Python types JSON cannot express, following the observed value."""
    if isinstance(expected, float) and type(observed) is int and expected.is_integer():
        return int(expected)
    if isinstance(expected, list) and isinstance(observed, list | tuple):
        like = list(observed)
        items = [_align(v, like[min(i, len(like) - 1)] if like else _NO_VALUE)
                 for i, v in enumerate(expected)]
        return tuple(items) if isinstance(observed, tuple) else items
    if isinstance(expected, dict) and isinstance(observed, dict):
        keys = {str(k): k for k in observed}
        return {keys.get(k, k): _align(v, observed.get(keys.get(k, k), _NO_VALUE))
                for k, v in expected.items()}
    return expected


def _source(value: Any) -> str:
    if isinstance(value, float) and not math.isfinite(value):
        return f"float({str(value)!r})"
    if isinstance(value, list):
        return "[" + ", ".join(_source(v) for v in value) + "]"
    if isinstance(value, tuple):
        return "(" + ", ".join(_source(v) for v in value) + ("," if len(value) == 1 else "") + ")"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k!r}: {_source(v)}" for k, v in value.items()) + "}"
    return repr(value)


def to_python_literal(expected: Any, observed_repr: str | None = None) -> str:
    """A JSON value as Python source; 81.0 becomes 81 when today's value is an int."""
    if observed_repr is not None:
        with contextlib.suppress(ValueError, SyntaxError):
            expected = _align(expected, ast.literal_eval(observed_repr))
    return _source(expected)


def _one_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def pin_test(twin: GeneratedTest, expected_src: str, rule: RuleCard,
             oracle: OracleOut) -> GeneratedTest:
    """A new test: the twin with observe(expr) turned into an assert on the documented value."""
    statement = observe_calls(twin.source)[0]
    lines = rewrite_observes(twin, [expected_src]).split("\n")
    indent = " " * statement.col_offset
    lines[statement.lineno - 1 : statement.lineno - 1] = [
        f"{indent}# Rule {rule.rule_id} ({rule.doc_location}): "
        f"{_one_line(oracle.derivation, 200)}",
        f"{indent}# Observed on current code: {_one_line(twin.observed[0], 200)}",
    ]
    return twin.model_copy(update={
        "source": "\n".join(lines), "pinned": True, "expected_repr": expected_src,
        "derivation": oracle.derivation, "from_example": oracle.from_example})


def keep_todays_value(job: TargetJob, twin: GeneratedTest) -> None:
    """The twin of a failing rule test joins the suite as a protect test of today's value, so
    that a later change at the rule's inputs is noticed (ARCHITECTURE §13, step 6)."""
    recorded = twin.model_copy(update={
        "kind": "protect", "source": rewrite_observes(twin, [twin.observed[0]])})
    recorded = rename(recorded.model_copy(update={"name": twin.name}), {*job.tests, twin.name})
    job.tests[recorded.name] = recorded
    job.kept.append(recorded.name)


def _more_samples(job: TargetJob, inp, observed: str) -> list[str]:
    samples: list[str] = []
    for n in range(2, job.profile.oracle_samples_on_failure + 1):
        try:
            out = ask_oracle(job.router, inp, sample=n)
        except LLMError as exc:
            job.notes.append(f"oracle sample {n} failed: {str(exc)[:200]}")
            continue
        samples.append(to_python_literal(out.expected, observed) if out.applicable
                       else "not applicable")
    return samples


def hunt_rule(job: TargetJob, ob: Obligation) -> Candidate | None:
    """Twin -> oracle -> pin -> run. A pinned test that fails twice is a candidate bug."""
    twin = make_twin(job, ob)
    if twin is None:
        return None
    inp = oracle_input_for(job, twin)
    out = ask_oracle(job.router, inp)
    if not out.applicable or out.expected is None:
        ob.status = "waived"
        ob.reason = (out.reason_if_not_applicable or "oracle: not applicable"
                     if not out.applicable else "oracle gave no value")
        return None
    observed = twin.observed[0]
    expected = to_python_literal(out.expected, observed)
    pinned = pin_test(twin, expected, inp.rule, out)
    job.save_work(f"pinned_{ob.id}", assemble_module([pinned]))
    runs = []
    for seed in _PIN_SEEDS:
        result = _run(job, pinned, "pin", seed=seed)
        runs.append(next((o for o in result.outcomes if o.name == pinned.name), None))
    if all(o is not None and o.outcome == "passed" for o in runs):
        ob.status, ob.reason, ob.test_names = "closed", None, [pinned.name]
        job.tests[pinned.name] = pinned
        job.kept.append(pinned.name)
        return None
    if all(o is not None and o.outcome == "failed" and o.failure_kind == "assertion"
           for o in runs):
        ob.status, ob.test_names = "finding", [pinned.name]
        ob.reason = _one_line(f"expected {expected}, observed {observed}", 400)
        job.tests[pinned.name] = pinned  # not in job.kept: it does not pass
        candidate = Candidate(
            id=f"C-{target_slug(job.target.node_id)}-{len(job.candidates) + 1}",
            target=job.target.node_id, test=pinned, rule=inp.rule, failure=runs[-1],
            observed_repr=observed, expected_repr=expected)
        job.candidates.append(candidate)
        keep_todays_value(job, twin)
        candidate.oracle_samples = _more_samples(job, inp, observed)
        return candidate
    kinds = ", ".join("not run" if o is None else o.failure_kind or o.outcome for o in runs)
    ob.status, ob.reason = "open", f"pinned test unstable: {kinds}"
    return None


def hunt_rules(job: TargetJob) -> None:
    """Every open rule item, in id order. A failed model call leaves only that item open."""
    items = sorted((o for o in job.obligations.values() if o.kind == "rule" and o.status == "open"),
                   key=lambda o: int(o.id[1:]))
    for ob in items:
        job.check_deadline()
        try:
            hunt_rule(job, ob)
        except LLMError as exc:
            ob.reason = f"model call failed: {str(exc)[:200]}"
            job.notes.append(f"{ob.id}: {ob.reason}")
