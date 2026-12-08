"""The final Component 1 review fixes: workspace lock, snapshots, saved suites, oracle input,
evidence checks and error handling. Offline."""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import portalocker
import pytest
from test_change_flow import _commit, _fake, repo  # noqa: F401  (fixture)
from test_ladder import _candidate

from testpulse import ledger
from testpulse.change.verify_change import _suite_tests
from testpulse.config import settings
from testpulse.generate.observe import mask_observe
from testpulse.generate.suite_store import load_suite
from testpulse.hunt.oracle import blind_signature
from testpulse.kb.knowledge_base import compute_workspace_id
from testpulse.models import Finding, GeneratedTest, Obligation, RuleExample
from testpulse.prepare.rulebook import documented_examples
from testpulse.prepare.snapshot import create_snapshot
from testpulse.sandbox.runner import _read_observed
from testpulse.service import verify_change
from testpulse.triage.ladder import LadderContext, answer_strength, run_ladder
from testpulse.triage.report import merge_findings
from testpulse.workflow.change_graph import plan_updates
from testpulse.workflow.snapshot_graph import _carry_rule_tests
from testpulse.workspace_lock import WorkspaceBusy, workspace_lock

NODE = "app/logic.py::order_total"


# -- workspace lock -------------------------------------------------------------

def test_workspace_lock_refuses_a_second_holder_and_fails_orphaned_runs() -> None:
    ledger.start_run("snapshot", "r", "w", "standard", run_id="old-run")
    ledger.start_run("snapshot", "r", "w", "standard", run_id="queued-run", status="queued")
    with workspace_lock("test"), workspace_lock("nested"):  # re-entrant in one process
        assert ledger.run_with_targets("old-run")["status"] == "failed"
        assert ledger.run_with_targets("queued-run")["status"] == "queued"

    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.workspace_dir / "workspace.lock", "a+") as other:  # another process
        portalocker.lock(other, portalocker.LOCK_EX | portalocker.LOCK_NB)
        try:
            with pytest.raises(WorkspaceBusy, match="in use"), workspace_lock("test"):
                pass
        finally:
            portalocker.unlock(other)
    with workspace_lock("test"):  # free again
        pass


# -- snapshots --------------------------------------------------------------------

def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@e.com",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True,
                   stdin=subprocess.DEVNULL)


def test_snapshot_copies_only_what_git_keeps(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    for rel, text in {"app/a.py": "x = 1\n", "notes.py": "y = 2\n", "secrets.json": "{}",
                      "build/lib/a.py": "x = 1\n", ".env": "K=1\n",
                      ".gitignore": "secrets.json\nbuild/\n"}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text, encoding="utf-8")
    _git(src, "init")
    _git(src, "add", "app/a.py", ".gitignore")
    _git(src, "commit", "-m", "init")

    copied = create_snapshot(src, tmp_path / "snap")
    assert (copied / "app" / "a.py").exists() and (copied / "notes.py").exists()  # untracked
    for gone in ("secrets.json", "build", ".env", ".git"):
        assert not (copied / gone).exists()

    plain = tmp_path / "plain"  # not a git work tree: everything but the fixed patterns
    (plain / "secrets.json").parent.mkdir(parents=True)
    (plain / "secrets.json").write_text("{}", encoding="utf-8")
    (plain / ".env").write_text("K=1\n", encoding="utf-8")
    copied = create_snapshot(plain, tmp_path / "snap2")
    assert (copied / "secrets.json").exists() and not (copied / ".env").exists()


# -- saved suites across change runs ------------------------------------------------

def test_an_unfixed_regression_is_never_recorded_as_normal(
        repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    first, second, third = _commit(repo, 0), _commit(repo, 5), _commit(repo, 7)
    _fake(monkeypatch, "regression")
    workspace = compute_workspace_id(repo)
    verify_change(str(repo), first, second, "add a fee", settings=settings)
    assert "== 200" in load_suite(workspace, NODE, settings)[0]

    # the next change starts from the regressed code; the saved suite is not rebuilt on it
    out = verify_change(str(repo), second, third, "add a fee", settings=settings)
    assert "== 200" in load_suite(workspace, NODE, settings)[0]
    assert [(u["target"], u["test_name"]) for u in out["unaccepted"]] == [(NODE, "test_total")]
    report = Path(out["report_path"]).read_text(encoding="utf-8")
    assert "### Already different on base (1)" in report


def test_suite_tests_know_their_rule() -> None:
    source = ("import pytest\n\n\n@pytest.mark.tp_bug_hunt\ndef test_r():\n"
              "    # Rule R-abc123-2 (docs > x): because\n    assert f(1) == 2\n\n\n"
              "def test_p():\n    assert f(2) == 3\n")
    tests = _suite_tests(source, {"kinds": {"test_r": "bug_hunt", "test_p": "protect"}}, NODE)
    assert (tests["test_r"].pinned, tests["test_r"].rule_id) == (True, "R-abc123-2")
    assert (tests["test_p"].pinned, tests["test_p"].rule_id) == (False, None)


def test_an_intended_change_keeps_rule_tests_that_still_pass(
        monkeypatch: pytest.MonkeyPatch) -> None:
    rule = {"id": "O2", "target": NODE, "kind": "rule", "rule_id": "R-1", "detail": "rule"}
    branch = {"id": "O1", "target": NODE, "kind": "branch", "detail": "branch"}
    carried = [{"name": "test_r", "target": NODE, "kind": "bug_hunt", "source": "x",
                "pinned": True, "rule_id": "R-1"}]
    state = {"workspace_id": "w", "targets": [{"node_id": NODE}], "changed_nodes": [NODE],
             "verdicts": [{"target": NODE, "verdict": "intended"}],
             "obligations": {NODE: [branch, rule]}, "carry": {NODE: carried}}
    monkeypatch.setattr("testpulse.workflow.change_graph.load_suite", lambda *a, **k: ("", {}))
    [(target, mode, obligations, carry)] = plan_updates(state, settings)
    assert (mode, carry) == ("full", carried) and rule in obligations

    job = SimpleNamespace(tests={}, kept=[], obligations={
        o["id"]: Obligation.model_validate(o) for o in (branch, rule)})
    _carry_rule_tests(job, [GeneratedTest.model_validate(carried[0])])
    assert job.kept == ["test_r"]
    assert (job.obligations["O2"].status, job.obligations["O2"].test_names) == (
        "closed", ["test_r"])  # this rule is not hunted again
    assert job.obligations["O1"].status == "open"


# -- what the oracle sees and how its answer is weighed -------------------------------

def test_oracle_sees_no_default_values_and_no_helper_prose() -> None:
    function = ast.parse("def ship(total: int, threshold: int = 6000, *, flat=FLAT) -> int:\n"
                         "    pass\n").body[0]
    assert blind_signature(function) == "def ship(total: int, threshold: int=..., *, flat=...) -> int"

    helper = 'def make():\n    """Truncates, so 1007 gives 80."""\n    return f("Ann")\n'
    test = GeneratedTest(name="test_a", target=NODE, kind="bug_hunt",
                         imports=["from app import f", helper],
                         source='def test_a():\n    """gives 80"""\n    "note: 80"\n'
                                "    observe(make())\n")
    masked = mask_observe(test)
    assert "80" not in masked and "Truncates" not in masked and "'Ann'" in masked


def test_rule_examples_must_be_in_the_section() -> None:
    text = "Tax is 8%, rounded half-up: **1,007 → 81**. A taxable 1006 gives 80."
    examples = [RuleExample(input="1007 cents", output="81"), RuleExample(input="1006", output="80"),
                RuleExample(input="2000", output="160")]
    assert documented_examples(examples, text) == examples[:2]


def test_from_example_counts_only_when_an_example_backs_it() -> None:
    assert answer_strength(_candidate(from_example=True)) == "example"  # 1007 -> 81
    assert answer_strength(_candidate(from_example=True, expected="99")) == "single"

    spaced = _candidate(from_example=True)  # the docs group digits: "1 007 cents"
    spaced.rule.examples = [RuleExample(input="1 007 cents", output="81 cents (80.56 → 81)")]
    assert answer_strength(spaced) == "example"

    commented = _candidate(from_example=True)  # a number only in a comment does not count
    commented.rule.examples = [RuleExample(input="80.56", output="81")]
    commented.test.source = ("def test_a():\n    # 1007 x 8% = 80.56 -> 81\n"
                             "    assert f(1007) == 81\n")
    assert answer_strength(commented) == "single"


def test_the_ladder_never_raises() -> None:
    ctx = LadderContext(router=None, kb=None, snapshot_dir=Path("."), targets={}, cards=[])
    result = run_ladder(_candidate(), ctx)
    assert result.finding is not None and result.finding.tier == "needs_decision"
    assert result.finding.flags == ["ladder_error"]


def test_observed_values_are_checked_on_the_host() -> None:
    rows = [{"test": "t", "index": 0, "repr": "__import__('os').system('x')", "ok": True},
            {"test": "u", "index": 0, "repr": "[1, {'a': None}]", "ok": True}]
    observed, errors = _read_observed("\n".join(json.dumps(r) for r in rows))
    assert set(errors) == {"t"} and observed["u"] == ["[1, {'a': None}]"]


def test_findings_of_one_rule_on_one_function_are_merged() -> None:
    def finding(n: int, tier: str, score: float, rule: str = "R-1") -> Finding:
        return Finding(id=f"F-{n}", tier=tier, target=NODE, file="f", line=1, rule_id=rule,
                       rule_quote="q", doc_location="d", expected="1", observed="2",
                       derivation="", strength="single", flags=[], judge_score=score,
                       judge_reason="", test_code="", run_command="", log_tail="")

    notes: list[str] = []
    kept = merge_findings([finding(1, "medium", 0.9), finding(2, "high", 0.6),
                           finding(3, "high", 0.8), finding(4, "medium", 0.1, "R-2")], notes)
    assert [f.id for f in kept] == ["F-3", "F-4"]
    assert len(notes) == 2 and notes[0].startswith("F-2 merged into F-3")
