"""The evidence ladder: structure, answer strength, localisation and flags are plain code; one
judge score is added; the tier comes from a fixed table (ARCHITECTURE §8)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import structlog
from pydantic import BaseModel, Field

from testpulse.generate.writer import assemble_module
from testpulse.kb.code_facts import collect_module_constants, referenced_names
from testpulse.kb.graph.queries import behavioural_successors
from testpulse.kb.knowledge_base import KnowledgeBase
from testpulse.llm.prompts import render
from testpulse.llm.router import BudgetExceeded, LLMError, LLMRouter
from testpulse.models import Candidate, Finding, RuleCard, Target, Tier
from testpulse.prepare.rulebook import numbers_in

FALSE_ALARM_FLAGS = ("float_value", "time_or_id_like", "layer_mismatch", "weak_link",
                     "conflicting_rule")
_ISO_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_LONG_HEX = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])")
_MIN_LINK = 0.6

logger = structlog.get_logger(__name__)


class TriageJudgeOut(BaseModel):
    score: float = Field(ge=-1, le=1)  # 1 = certainly a real app bug, -1 = certainly a test error
    reason: str


@dataclass
class LadderContext:
    router: LLMRouter
    kb: KnowledgeBase
    snapshot_dir: Path
    targets: dict[str, Target]  # node id -> target
    cards: list[RuleCard]  # the whole rule book
    candidates: list[Candidate] = field(default_factory=list)  # every candidate of the run
    run_dir: Path | None = None  # where the findings' runnable tests go
    tp_setup: str = ""
    dropped: list[str] = field(default_factory=list)  # candidates judged a fault of the test


@dataclass
class LadderResult:
    finding: Finding | None  # None when dropped as Problem A
    dropped_reason: str | None


def _parsed(text: str) -> str | None:
    try:
        return ast.dump(ast.parse(text, mode="eval").body)
    except SyntaxError:
        return None


def structure_ok(c: Candidate) -> tuple[bool, str]:
    """The failure is the pinned assertion itself, in the test file."""
    if c.failure.failure_kind != "assertion":
        return False, f"the failure is {c.failure.failure_kind}, not an assertion"
    file = (c.failure.location or "").rpartition(":")[0]
    if not PurePosixPath(file.replace("\\", "/")).name.startswith("test_"):
        return False, f"the failure is not in the test file ({c.failure.location})"
    expected = _parsed(c.expected_repr)
    try:
        tree = ast.parse(c.test.source)
    except SyntaxError:
        return False, "the pinned test does not parse"
    pinned = [n for n in ast.walk(tree)
              if isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare)
              and isinstance(n.test.ops[0], ast.Eq)
              and ast.dump(n.test.comparators[0]) == expected]
    if len(pinned) != 1:
        return False, f"the pinned test asserts the expected value {len(pinned)} times"
    return True, ""


def _same_value(a: str, b: str) -> bool:
    try:
        return ast.literal_eval(a) == ast.literal_eval(b)
    except (ValueError, SyntaxError):
        return a == b


def _literal(text: str):
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def example_backed(c: Candidate) -> bool:
    """The oracle's `from_example` claim, checked: some example of the card gives the expected
    value, and the numbers of its input are in the test's code (not its comments, which are
    the oracle's and the Writer's words)."""
    expected = _literal(c.expected_repr)
    try:
        code = ast.unparse(ast.parse(c.test.source))
    except SyntaxError:
        return False
    test_numbers = numbers_in(code)
    for example in c.rule.examples:
        if not numbers_in(example.input) <= test_numbers:
            continue
        output = example.output.lower()
        if isinstance(expected, bool) or expected is None:
            matched = str(expected).lower() in output
        elif isinstance(expected, int | float):
            matched = float(expected) in numbers_in(example.output)
        elif isinstance(expected, str):
            matched = bool(expected.strip()) and expected.strip().lower() in output
        else:  # a container: every number the example gives is in the expected value
            wanted = numbers_in(example.output)
            matched = bool(wanted) and wanted <= numbers_in(c.expected_repr)
        if matched:
            return True
    return False


def answer_strength(c: Candidate) -> str:
    if c.test.from_example and example_backed(c):
        return "example"
    if not c.oracle_samples:
        return "single"
    agree = all(_same_value(s, c.expected_repr) for s in c.oracle_samples)
    return "consistent" if agree else "split"


def _value_line(function: ast.AST) -> ast.stmt:
    """The statement that produces the target's value: its last `return <value>`."""
    returns = [n for n in ast.walk(function) if isinstance(n, ast.Return) and n.value is not None]
    return max(returns, key=lambda n: n.lineno) if returns else function.body[-1]


def _frame_in_app(message: str, snapshot_dir: Path) -> tuple[str, int] | None:
    """The deepest traceback frame that is a file of the app (not a test)."""
    found = None
    for path, line in re.findall(r"^([^\s:][^\n]*?\.py):(\d+):", message, re.MULTILINE):
        rel = path.replace("\\", "/").split("/work/app/")[-1].removeprefix("../app/")
        if (not PurePosixPath(rel).name.startswith("test_") and "site-packages" not in rel
                and not Path(rel).is_absolute() and (snapshot_dir / rel).is_file()):
            found = rel, int(line)
    return found


def localise(c: Candidate, kb: KnowledgeBase, snapshot_dir: Path) -> dict:
    """{file, line, source_line, constants} of the code that produced the observed value."""
    attrs = kb.graph.nodes.get(c.target, {})
    file = str(attrs.get("source_file") or c.target.split("::")[0])
    frame = _frame_in_app(c.failure.message, Path(snapshot_dir))
    if frame:
        file = frame[0]
    try:
        source = (Path(snapshot_dir) / file).read_text(encoding="utf-8-sig", errors="replace")
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return {"file": file, "line": None, "source_line": "", "constants": []}
    lines = source.splitlines()
    if frame:
        line, text = frame[1], lines[frame[1] - 1].strip()
    else:
        start = int(attrs.get("line_start") or 0)
        function = next(
            (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
             and start in (n.lineno, *(d.lineno for d in n.decorator_list))), None)
        if function is None:
            return {"file": file, "line": None, "source_line": "", "constants": []}
        statement = _value_line(function)
        line = statement.lineno
        text = "\n".join(lines[line - 1 : statement.end_lineno]).strip()
    read = {n for n in referenced_names(text) if n.isupper()}
    constants = []
    if read:
        for snippet in collect_module_constants(kb.graph, Path(snapshot_dir), [c.target]):
            assignment = snippet.split("\n", 1)[1]
            if assignment.split("=")[0].split(":")[0].strip() in read:
                constants.append(assignment.strip())
    return {"file": file, "line": line, "source_line": text, "constants": constants}


def _is_float(text: str) -> bool:
    try:
        return isinstance(ast.literal_eval(text), float)
    except (ValueError, SyntaxError):
        return False


def flags_for(c: Candidate, all_candidates: list[Candidate], cards: list[RuleCard],
              target: Target, graph=None) -> list[str]:
    flags: list[str] = []
    values = (c.expected_repr, c.observed_repr)
    if _is_float(c.observed_repr):
        flags.append("float_value")
    if any(_ISO_DATETIME.search(v) or _LONG_HEX.search(v) for v in values):
        flags.append("time_or_id_like")
    layer = c.rule.layer
    mismatch = ((layer == "api" and target.scope == "unit")
                or (layer == "service" and target.scope == "integration"))
    if mismatch and layer == "service" and graph is not None and c.target in graph:
        called = set(behavioural_successors(graph, c.target))
        mismatch = not any(link.node_id in called for link in c.rule.links)
    if mismatch:
        flags.append("layer_mismatch")
    if max((ln.confidence for ln in c.rule.links if ln.node_id == c.target), default=0) < _MIN_LINK:
        flags.append("weak_link")
    mine = {e.input.strip().lower(): e.output.strip().lower() for e in c.rule.examples}
    if any(mine.get(e.input.strip().lower(), e.output.strip().lower()) != e.output.strip().lower()
           for card in cards if card.rule_id != c.rule.rule_id
           and any(ln.node_id == c.target and ln.confidence >= 0.5 for ln in card.links)
           for e in card.examples):
        flags.append("conflicting_rule")
    if any(o.id != c.id and o.rule.rule_id == c.rule.rule_id for o in all_candidates):
        flags.append("repeated")
    if answer_strength(c) == "example":
        flags.append("example_mismatch")
    return flags


def build_judge_messages(test_source: str, failure: str, rule: RuleCard, loc: dict,
                         derivation: str, observed: str, expected: str) -> list[dict]:
    """Everything the judge sees. No Writer conversation, no other target."""
    examples = "\n".join(f"{e.input} -> {e.output}" for e in rule.examples) or "(none)"
    code = f"{loc['file']}:{loc['line']}\n{loc['source_line']}"
    if loc["constants"]:
        code += "\n" + "\n".join(loc["constants"])
    user = "\n\n".join([
        f"RULE QUOTE:\n{rule.quote}",
        f"STATEMENT:\n{rule.statement}",
        f"EXAMPLES:\n{examples}",
        f"TEST:\n{test_source}",
        f"EXPECTED: {expected}\nOBSERVED: {observed}",
        f"FAILURE:\n{failure[:3000]}",
        f"CODE THAT PRODUCED THE VALUE:\n{code}",
        f"DERIVATION OF THE EXPECTED VALUE:\n{derivation}",
    ])
    return [{"role": "system", "content": render("triage_judge")},
            {"role": "user", "content": user}]


def judge(router: LLMRouter, c: Candidate, loc: dict) -> TriageJudgeOut:
    messages = build_judge_messages(
        assemble_module([c.test]), c.failure.message, c.rule, loc, c.test.derivation or "",
        c.observed_repr, c.expected_repr)
    return router.complete_structured("triage_judge", messages, TriageJudgeOut)


def assign_tier(strength: str, flags: list[str], score: float) -> Tier | None:
    """The table of ARCHITECTURE §8; None = dropped as a fault of the test (Problem A)."""
    flagged = any(f in FALSE_ALARM_FLAGS for f in flags)
    if score <= -0.5 and flagged and strength != "example":
        return None
    if strength == "split" or (score <= -0.5 and strength in ("example", "consistent")):
        return "needs_decision"
    if strength == "single" or score < 0.5:
        return "medium"
    return "confirmed" if strength == "example" and not flagged else "high"


def _finding(c: Candidate, tier: Tier, file: str, line: int | None, strength: str,
             flags: list[str], score: float | None, reason: str) -> Finding:
    return Finding(
        id=f"F-{c.id.removeprefix('C-')}", tier=tier, target=c.target, file=file, line=line,
        rule_id=c.rule.rule_id, rule_quote=c.rule.quote, doc_location=c.rule.doc_location,
        expected=c.expected_repr, observed=c.observed_repr, derivation=c.test.derivation or "",
        strength=strength, flags=flags, judge_score=score, judge_reason=reason,
        test_code=assemble_module([c.test]), run_command="", log_tail=c.failure.message)


def run_ladder(c: Candidate, ctx: LadderContext) -> LadderResult:
    """Never raises: a candidate whose ladder fails is reported as `needs_decision`, so one
    unexpected error neither ends the run nor hides a possible bug."""
    try:
        return _climb(c, ctx)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ladder.failed", candidate=c.id, error=str(exc)[:300])
        return LadderResult(_finding(
            c, "needs_decision", c.target.split("::")[0], None, "single", ["ladder_error"], None,
            f"the evidence ladder failed ({type(exc).__name__}: {str(exc)[:200]}); "
            "judge this one by hand"), None)


def _climb(c: Candidate, ctx: LadderContext) -> LadderResult:
    ok, why = structure_ok(c)
    if not ok:
        return LadderResult(None, f"structure: {why}")
    strength = answer_strength(c)
    loc = localise(c, ctx.kb, ctx.snapshot_dir)
    flags = flags_for(c, ctx.candidates, ctx.cards, ctx.targets[c.target], ctx.kb.graph)
    try:
        verdict = judge(ctx.router, c, loc)
        score, reason = verdict.score, verdict.reason
    except (LLMError, BudgetExceeded) as exc:  # the measured evidence still stands
        score, reason = None, f"judge unavailable: {str(exc)[:200]}"
    tier = assign_tier(strength, flags, 0.0 if score is None else score)
    if tier is None:
        return LadderResult(None, f"judge {score:g} with {', '.join(flags)}: {reason}")
    return LadderResult(_finding(c, tier, loc["file"], loc["line"], strength, flags, score,
                                 reason), None)
