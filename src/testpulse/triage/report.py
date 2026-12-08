"""Findings from the run's candidates, and `report.md` (M5 Task 2)."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.models import Candidate, ChangeVerdict, Finding, TargetResult
from testpulse.prepare.setup_file import support_files
from testpulse.triage.ladder import LadderContext, run_ladder

TIERS = ("confirmed", "high", "medium", "needs_decision")
_VERDICT_ORDER = ("regression", "unclear", "intended")
_PARALLEL_JUDGES = 4


def build_findings(run_id: str, candidates: list[Candidate], ctx: LadderContext) -> list[Finding]:
    """Run every candidate up the ladder. Dropped ones are noted in `ctx.dropped`; each
    finding's test is written, runnable, to `runs/<id>/finding_tests/`."""
    ctx.candidates = list(candidates)
    if not candidates:
        return []
    with ThreadPoolExecutor(max_workers=_PARALLEL_JUDGES) as pool:
        results = list(pool.map(lambda c: run_ladder(c, ctx), candidates))
    findings: list[Finding] = []
    for candidate, result in zip(candidates, results, strict=True):
        if result.finding is None:
            ctx.dropped.append(f"dropped {candidate.id} (test {candidate.test.name}, rule "
                               f"{candidate.rule.rule_id}): {_one_line(result.dropped_reason)}")
        else:
            findings.append(result.finding)
    findings = merge_findings(findings, ctx.dropped)
    if findings and ctx.run_dir is not None:
        folder = (ctx.run_dir / "finding_tests").resolve()
        folder.mkdir(parents=True, exist_ok=True)
        for name, source in {**support_files(ctx.tp_setup), "pytest.ini": "[pytest]\n"}.items():
            (folder / name).write_text(source, encoding="utf-8")
        for finding in findings:
            file = folder / f"test_{finding.id.replace('-', '_')}.py"
            file.write_text(finding.test_code, encoding="utf-8")
            finding.run_command = f'python -m pytest "{file}"'
    return sorted(findings, key=lambda f: (TIERS.index(f.tier), f.target, f.id))


def merge_findings(findings: list[Finding], notes: list[str]) -> list[Finding]:
    """One finding per (target, rule): several failing tests of one rule on one function are
    one problem. The strongest is kept (tier, then judge score); the others are noted."""
    def rank(f: Finding) -> tuple:
        return (TIERS.index(f.tier), -(f.judge_score if f.judge_score is not None else -2), f.id)

    kept: dict[tuple[str, str], Finding] = {}
    for finding in sorted(findings, key=rank):
        key = (finding.target, finding.rule_id)
        if key in kept:
            notes.append(f"{finding.id} merged into {kept[key].id}: same function and rule "
                         f"(expected {finding.expected}, observed {finding.observed})")
        else:
            kept[key] = finding
    return list(kept.values())


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())[:600]


def _finding_section(f: Finding) -> list[str]:
    flags = ", ".join(f.flags) or "none"
    score = "-" if f.judge_score is None else f"{f.judge_score:+.2f}"
    return [
        "", f"#### {f.target} breaks {f.rule_id}", "",
        f"{f.id}. Rule ({f.doc_location}):", *(f"> {line}" for line in f.rule_quote.splitlines()),
        "", f"Expected `{f.expected}`, observed `{f.observed}` (answer strength: {f.strength}).",
        "", f"Derivation: {_one_line(f.derivation)}", "",
        f"Where: `{f.file}:{f.line}`", "",
        f"Flags: {flags}.", "", f"Judge {score}: {_one_line(f.judge_reason)}", "",
        "```python", f.test_code.rstrip(), "```", "", f"Run: `{f.run_command}`",
    ]


def _findings_section(findings: list[Finding], env: dict[str, str]) -> list[str]:
    out = ["", f"## Findings ({len(findings)})"]
    if not findings:
        return [*out, "", "No bug was found by a rule check."]
    out += ["", "To run a finding's test, put these variables in the shell once (PowerShell), "
                "then use its command. The test's folder already holds tp_setup.py, tp_helpers.py "
                "and conftest.py; the environment needs pytest, time-machine and the app's "
                "dependencies.", "",
            "```powershell", *(f'$env:{k}="{v}"' for k, v in env.items()), "```"]
    for tier in TIERS:
        group = [f for f in findings if f.tier == tier]
        if group:
            out += ["", f"### {tier} ({len(group)})"]
            for finding in group:
                out += _finding_section(finding)
    return out


def _changes_section(verdicts: list[ChangeVerdict], updates: list[dict],
                     unaccepted: list[dict] | None = None) -> list[str]:
    out = ["", f"## Behaviour changes ({len(verdicts)})"]
    if not verdicts:
        out += ["", "No saved test changed its value."]
    for label in _VERDICT_ORDER:
        group = [v for v in verdicts if v.verdict == label]
        if group:
            out += ["", f"### {label} ({len(group)})"]
            out += [f"- `{v.target}` / `{v.test_name}`: `{v.old_value}` -> `{v.new_value}`. "
                    f"{_one_line(v.reason)}" for v in group]
    if unaccepted:
        out += ["", f"### Already different on base ({len(unaccepted)})", "",
                "These saved tests fail on the base code too: a difference reported earlier and "
                "not fixed, or code changed without a TestPulse run. The saved suite keeps the "
                "last accepted behaviour until a snapshot run or an `intended` change replaces it."]
        out += [f"- `{u['target']}` / `{u['test_name']}`"
                + (" (rule test)" if u.get("rule_test") else "")
                + f": base {u['on_base']}; head {u['on_head']}" for u in unaccepted]
    if updates:
        out += ["", "### Saved suites updated"]
        out += [f"- `{u['target']}`: {u['reason']}" for u in updates]
    return out


def _targets_section(results: list[TargetResult], scopes: dict[str, str]) -> list[str]:
    out = ["", "## Targets", "",
           "| target | scope | closed / open / infeasible / waived / finding | tests kept "
           "| line coverage | mutation score | cost | seconds | status |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        counts = " / ".join(str(sum(o.status == s for o in r.obligations))
                            for s in ("closed", "open", "infeasible", "waived", "finding"))
        score = "-" if r.mutation_score is None else f"{r.mutation_score:.0%}"
        out.append(f"| {r.node_id} | {scopes.get(r.node_id, '-')} | {counts} | {len(r.kept_tests)} "
                   f"| {r.line_coverage:.0%} | {score} | ${r.cost_usd:.4f} | {r.seconds:.0f} "
                   f"| {r.status} |")
    return out


def _open_section(results: list[TargetResult]) -> list[str]:
    out = ["", "## Open obligations"]
    for r in results:
        pending = [o for o in r.obligations if o.status not in ("closed", "finding")]
        if not pending and not r.error:
            continue
        out += ["", f"### {r.node_id}"]
        out += [f"- {o.id} {o.status}: {o.detail} - {_one_line(o.reason) or 'not attempted'}"
                for o in pending]
        if r.error:
            out += ["", "```", r.error, "```"]
    return out if len(out) > 2 else [*out, "", "None."]


def _notes_section(results: list[TargetResult], extra: list[str]) -> list[str]:
    notes = [f"{r.node_id}: {_one_line(n)}" for r in results for n in r.notes
             if n.startswith("target raised")]
    notes += [_one_line(n) for n in extra]
    return ["", "## Notes", "", *([f"- {n}" for n in dict.fromkeys(notes)] or ["None."])]


def write_report(run_id: str, state: dict, findings: list[Finding],
                 settings: Settings | None = None) -> Path:
    """Write report.md and findings.json, and put the findings (and verdicts) in the ledger."""
    settings = settings or get_settings()
    run_dir = settings.workspace_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    results = [TargetResult.model_validate(r) for r in state.get("target_results", [])]
    scopes = {t["node_id"]: t["scope"] for t in state.get("targets", [])}
    seconds = time.time() - state["started_ts"] if state.get("started_ts") else 0
    out = [f"# TestPulse run {run_id}", "", f"Repository: {state['repo_path']}",
           f"Profile: {state['profile']}. Date: {datetime.now():%Y-%m-%d %H:%M}.",
           f"LLM cost: ${ledger.run_cost(run_id):.4f} (embedding calls not included). "
           f"Wall time: {seconds:.0f} s."]
    if "base_ref" in state:
        out += [f"Change: `{state['base_ref']}` -> `{state['head_ref']}`. Task: "
                f"{_one_line(state.get('task_statement'))}"]
        out += _changes_section([ChangeVerdict.model_validate(v) for v in state.get("verdicts", [])],
                                state.get("suite_updates", []), state.get("unaccepted", []))
    out += _findings_section(findings, state.get("run_env", {}))
    out += _targets_section(results, scopes)
    out += _open_section(results)
    out += _notes_section(results, [*state.get("notes", []), *state.get("errors", [])])
    path = run_dir / "report.md"
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    dumps = [f.model_dump(mode="json") for f in findings]
    (run_dir / "findings.json").write_text(json.dumps(dumps, indent=2), encoding="utf-8")
    ledger.save_findings(run_id, findings)
    return path
