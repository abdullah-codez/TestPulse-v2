"""The snapshot workflow: prepare → rulebook → plan → one worker per target → triage → report."""

from __future__ import annotations

import json
import time
import traceback
from functools import partial
from pathlib import Path

import structlog
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.generate.job import STRUCTURAL, TargetJob, target_lines, target_slug
from testpulse.generate.mutants import mutation_score
from testpulse.generate.protect import contribution_filter, protect_target
from testpulse.generate.suite_store import save_suite
from testpulse.hunt.pin import hunt_rules
from testpulse.kb.code_facts import derive_test_harness
from testpulse.kb.knowledge_base import KnowledgeBase, compute_workspace_id
from testpulse.llm.router import Budget, BudgetExceeded, LLMRouter
from testpulse.models import Finding, GeneratedTest, Obligation, Target, TargetResult
from testpulse.plan.obligations import build_obligations
from testpulse.plan.ranker import rank_targets
from testpulse.prepare.rulebook import build_rulebook, cards_for, load_rulebook
from testpulse.prepare.setup_file import build_setup_file, dummy_env, support_files
from testpulse.prepare.snapshot import assert_outside_repo, create_snapshot, sync_knowledge_base
from testpulse.sandbox.runner import close_pool, get_pool, make_runner
from testpulse.triage.ladder import LadderContext
from testpulse.triage.report import build_findings, write_report
from testpulse.workflow.state import ChangeState, SnapshotState, TargetTask

logger = structlog.get_logger(__name__)


def _knowledge_base(state: SnapshotState | TargetTask, settings: Settings) -> KnowledgeBase:
    """The knowledge base `prepare` built, loaded from disk. It is built from the run's copy of
    the code (never the repository itself) and named after the repository."""
    return KnowledgeBase(state["snapshot_dir"], kb_root=settings.kb_dir,
                         qdrant_path=settings.qdrant_path,
                         workspace_id=state.get("kb_id") or state["workspace_id"])


def _router(run_id: str, settings: Settings) -> LLMRouter:
    budget = Budget(settings.run_budget_usd, spent_usd=ledger.run_cost(run_id))
    return LLMRouter(settings, run_id=run_id, budget=budget)


def _prepare(state: SnapshotState, settings: Settings) -> dict:
    run_id, repo = state["run_id"], Path(state["repo_path"])
    workspace_id = compute_workspace_id(repo)
    ledger.start_run("snapshot", str(repo), workspace_id, state["profile"], run_id=run_id)
    snapshot = create_snapshot(repo, settings.workspace_dir / "runs" / run_id / "snapshot")
    kb = sync_knowledge_base(snapshot, settings, workspace_id=workspace_id)
    result = build_setup_file(
        kb, snapshot, lambda: make_runner(None, settings=settings, run_id=run_id),
        _router(run_id, settings), settings)
    update = {"workspace_id": workspace_id, "snapshot_dir": str(snapshot),
              "setup_dir": str(result.setup_dir)}
    if not result.ok:
        update["errors"] = [f"setup file failed: {result.error}"]
    return update


def _rulebook(state: SnapshotState, settings: Settings) -> dict:
    cards = build_rulebook(_knowledge_base(state, settings), Path(state["snapshot_dir"]),
                           _router(state["run_id"], settings), settings)
    return {"rule_count": len(cards)}


def _plan(state: SnapshotState, settings: Settings) -> dict:
    kb = _knowledge_base(state, settings)
    snapshot = Path(state["snapshot_dir"])
    cards = load_rulebook(state["workspace_id"], settings)
    targets = rank_targets(kb.graph, cards, kb.hashes, settings.max_targets,
                           state.get("requested_targets"), source_root=snapshot)
    obligations: dict[str, list[dict]] = {}
    for target in targets:
        items = build_obligations(target, snapshot, cards)
        obligations[target.node_id] = [o.model_dump(mode="json") for o in items]
        ledger.record_target(run_id=state["run_id"], node_id=target.node_id, scope=target.scope,
                             score=target.score, status="planned")
        ledger.record_obligations(state["run_id"], items)
    return {"targets": [t.model_dump(mode="json") for t in targets], "obligations": obligations}


def _line_coverage(job: TargetJob) -> float:
    lines = target_lines(job)
    if not lines or job.coverage is None:
        return 0.0
    return round(len(lines & set(job.coverage.executed_lines)) / len(lines), 3)


def _carry_rule_tests(job: TargetJob, tests: list[GeneratedTest]) -> None:
    """Rule tests from the saved suite that still pass are kept unchanged (never re-written),
    and each closes one open item of its rule, so that rule is not hunted again."""
    for test in tests:
        job.tests[test.name] = test
        job.kept.append(test.name)
        item = next((o for o in sorted(job.obligations.values(), key=lambda o: int(o.id[1:]))
                     if o.kind == "rule" and o.status == "open" and test.rule_id
                     and o.rule_id == test.rule_id), None)
        if item is not None:
            item.status, item.test_names = "closed", [test.name]
            item.reason = "kept from the saved suite: still passes"


def target_worker(task: TargetTask, settings: Settings) -> dict:
    """Protect and rule tests for one target. A failing target never stops the run."""
    started = time.monotonic()
    run_id = task["run_id"]
    target = Target.model_validate(task["target"])
    obligations = {o["id"]: Obligation.model_validate(o) for o in task["obligations"]}
    budget = Budget(task["budget_usd"])
    status, error = "done", None
    mode = task.get("mode", "full")
    job: TargetJob | None = None
    runner = pool = None
    clean = False  # the runner's app copy is known to be unchanged
    try:
        snapshot = Path(task["snapshot_dir"])
        kb = _knowledge_base(task, settings)
        tp_setup = (Path(task["setup_dir"]) / "tp_setup.py").read_text(encoding="utf-8")
        pool = get_pool(run_id, settings, snapshot, support_files(tp_setup),
                        dummy_env(derive_test_harness(kb.graph, snapshot)), task.get("pool", ""))
        runner = pool.acquire()
        job = TargetJob(
            target=target,
            obligations=obligations,
            cards=cards_for(target.node_id, load_rulebook(task["workspace_id"], settings)),
            profile=settings.profile(task["profile"]),
            settings=settings,
            router=LLMRouter(settings, run_id=run_id, target=target.node_id, budget=budget),
            runner=runner,
            kb=kb,
            snapshot_dir=snapshot,
            work_dir=settings.workspace_dir / "runs" / run_id / "work" / target_slug(target.node_id),
            file_source=(snapshot / target.file).read_text(encoding="utf-8-sig", errors="replace"),
            tp_setup=tp_setup,
            deadline_ts=task["deadline_ts"],
        )
        _carry_rule_tests(job, [GeneratedTest.model_validate(raw) for raw in task.get("carry", [])])
        try:
            if mode == "hunt":  # the saved suite stays as it is
                hunt_rules(job)
            else:
                protect_target(job)
        except BudgetExceeded as exc:
            status = "budget_exhausted"
            job.notes.append(f"stopped: {exc}")
            if mode != "hunt":
                contribution_filter(job)
        clean = True
        if mode != "hunt":
            save_suite(job, task["workspace_id"], run_id)
    except Exception as exc:  # noqa: BLE001 — reported as this target's result
        logger.warning("target.failed", target=target.node_id, error=str(exc)[:500])
        tail = "".join(traceback.format_exception(exc)[-4:])
        status, error = "error", f"{type(exc).__name__}: {str(exc)[:500]}\n{tail[-1500:]}"
    finally:
        if runner is not None:
            if clean:
                pool.release(runner)
            else:  # an error may have left a mutant in its app copy: never reuse it
                pool.discard(runner)

    result = TargetResult(
        node_id=target.node_id,
        status=status,
        obligations=list(obligations.values()),
        kept_tests=list(job.kept) if job else [],
        line_coverage=_line_coverage(job) if job else 0.0,
        mutation_score=mutation_score(job.mutants) if job else None,
        candidates=list(job.candidates) if job else [],
        notes=list(job.notes) if job else [],
        cost_usd=round(budget.spent_usd, 6),
        seconds=round(time.monotonic() - started, 1),
        error=error,
    )
    if job:
        ledger.record_mutants(run_id, target.node_id, job.mutants)  # final statuses
        job.work_dir.mkdir(parents=True, exist_ok=True)
        (job.work_dir / "notes.txt").write_text("\n".join(job.notes) + "\n", encoding="utf-8")
    ledger.update_target(run_id, target.node_id, status=status, kept_tests=len(result.kept_tests),
                         line_coverage=result.line_coverage, mutation_score=result.mutation_score,
                         cost_usd=result.cost_usd, seconds=result.seconds)
    if mode != "baseline":  # base and head number their checklists separately
        ledger.update_obligations(run_id, result.obligations)
    return {"target_results": [result.model_dump(mode="json")]}


def summarise(result: TargetResult, scope: str) -> dict:
    """One target's line of the report. Rule items are counted apart."""
    structural = [o for o in result.obligations if o.kind in STRUCTURAL]
    return {
        "node_id": result.node_id,
        "scope": scope,
        "status": result.status,
        "obligations_closed": sum(o.status == "closed" for o in structural),
        "obligations_open": sum(o.status == "open" for o in structural),
        **{f"rules_{status}": sum(o.kind == "rule" and o.status == status
                                  for o in result.obligations)
           for status in ("open", "closed", "finding", "waived", "infeasible")},
        "candidates": len(result.candidates),
        "tests_kept": len(result.kept_tests),
        "line_coverage": result.line_coverage,
        "mutation_score": result.mutation_score,
        "cost_usd": result.cost_usd,
        "seconds": result.seconds,
        "error": result.error,
    }


def summaries(state: SnapshotState | ChangeState) -> list[dict]:
    scopes = {t["node_id"]: t["scope"] for t in state.get("targets", [])}
    by_id = {r["node_id"]: TargetResult.model_validate(r) for r in state.get("target_results", [])}
    found = [f["target"] for f in state.get("findings", [])]
    return [{**summarise(by_id[n], scope), "findings": found.count(n)}
            for n, scope in scopes.items() if n in by_id]


def results_table(rows: list[dict]) -> str:
    lines = ["| target | scope | obligations closed/open | tests kept | line cov | mutation "
             "| rules ok/bug/waived/infeasible/open "
             "| cost | s | status |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        score = "-" if r["mutation_score"] is None else f"{r['mutation_score']:.0%}"
        lines.append(
            f"| {r['node_id']} | {r['scope']} | {r['obligations_closed']}/{r['obligations_open']}"
            f" | {r['tests_kept']} | {r['line_coverage']:.0%} | {score}"
            f" | {r['rules_closed']}/{r['rules_finding']}/{r['rules_waived']}"
            f"/{r['rules_infeasible']}/{r['rules_open']} | ${r['cost_usd']:.4f}"
            f" | {r['seconds']:.0f} | {r['status']} |")
    return "\n".join(lines)


def _fan_out(state: SnapshotState, settings: Settings) -> list[Send] | str:
    targets = state.get("targets") or []
    if not targets:
        return "triage"
    run_id = state["run_id"]
    share = max(0.0, settings.run_budget_usd - ledger.run_cost(run_id)) / len(targets)
    deadline = state["started_ts"] + settings.run_time_limit_seconds
    return [Send("target_worker", TargetTask(
        run_id=run_id, repo_path=state["repo_path"], workspace_id=state["workspace_id"],
        snapshot_dir=state["snapshot_dir"], profile=state["profile"],
        setup_dir=state["setup_dir"], target=target,
        obligations=state["obligations"][target["node_id"]], budget_usd=share,
        deadline_ts=deadline)) for target in targets]


def triage_node(state: SnapshotState | ChangeState, settings: Settings) -> dict:
    """Every candidate of the run goes up the evidence ladder (both workflows use this)."""
    run_id = state["run_id"]
    run_dir = settings.workspace_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    candidates = [c for raw in state.get("target_results", [])
                  for c in TargetResult.model_validate(raw).candidates]
    (run_dir / "candidates.json").write_text(
        json.dumps([c.model_dump(mode="json") for c in candidates], indent=2), encoding="utf-8")
    if not candidates:
        return {"findings": []}
    snapshot = Path(state["snapshot_dir"]).resolve()
    kb = _knowledge_base(state, settings)
    ctx = LadderContext(
        router=_router(run_id, settings), kb=kb, snapshot_dir=snapshot,
        targets={t["node_id"]: Target.model_validate(t) for t in state["targets"]},
        cards=load_rulebook(state["workspace_id"], settings), run_dir=run_dir,
        tp_setup=(Path(state["setup_dir"]) / "tp_setup.py").read_text(encoding="utf-8"))
    findings = build_findings(run_id, candidates, ctx)
    env = {"PYTHONPATH": str(snapshot), **dummy_env(derive_test_harness(kb.graph, snapshot))}
    return {"findings": [f.model_dump(mode="json") for f in findings], "notes": ctx.dropped,
            "run_env": env}


def report_node(state: SnapshotState | ChangeState, settings: Settings) -> dict:
    """Write the report, close the sandboxes and finish the run."""
    run_id = state["run_id"]
    close_pool(run_id)
    findings = [Finding.model_validate(f) for f in state.get("findings", [])]
    path = write_report(run_id, state, findings, settings)
    results = state.get("target_results") or []
    failed = bool(results) and all(r["status"] == "error" for r in results)
    ledger.finish_run(run_id, "failed" if failed else "done", ledger.run_cost(run_id),
                      report_path=str(path), error="every target failed" if failed else None)
    return {"report_path": str(path)}

def build_snapshot_graph(checkpointer=None, *, stop_after_plan: bool = False,
                         settings: Settings | None = None) -> CompiledStateGraph:
    settings = settings or get_settings()
    graph = StateGraph(SnapshotState)
    for name, node in (("prepare", _prepare), ("rulebook", _rulebook), ("plan", _plan)):
        graph.add_node(name, partial(node, settings=settings))
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges("prepare", lambda s: END if s.get("errors") else "rulebook",
                                ["rulebook", END])
    graph.add_edge("rulebook", "plan")
    if stop_after_plan:
        graph.add_edge("plan", END)
    else:
        graph.add_node("target_worker", partial(target_worker, settings=settings))
        graph.add_node("triage", partial(triage_node, settings=settings))
        graph.add_node("report", partial(report_node, settings=settings))
        graph.add_conditional_edges("plan", partial(_fan_out, settings=settings),
                                    ["target_worker", "triage"])
        graph.add_edge("target_worker", "triage")
        graph.add_edge("triage", "report")
        graph.add_edge("report", END)
    return graph.compile(checkpointer=checkpointer)


def run_snapshot(repo_path: str, settings: Settings, targets: list[str] | None = None,
                 profile: str | None = None, *, stop_after_plan: bool = False,
                 run_id: str | None = None) -> SnapshotState:
    """Run the workflow, checkpointed under the run id."""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"repository not found: {repo}")
    assert_outside_repo(repo, settings.workspace_dir)
    chosen = settings.profile(profile).name
    run_id = run_id or ledger.new_run_id()
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    initial: SnapshotState = {"run_id": run_id, "repo_path": str(repo), "profile": chosen,
                              "requested_targets": targets, "errors": [],
                              "target_results": [], "started_ts": time.time()}
    config = {"configurable": {"thread_id": run_id},
              "max_concurrency": settings.effective_workers()}
    status, error, state = "failed", "interrupted", {}
    try:
        with SqliteSaver.from_conn_string(str(settings.workspace_dir / "checkpoints.db")) as saver:
            graph = build_snapshot_graph(saver, stop_after_plan=stop_after_plan, settings=settings)
            state = graph.invoke(initial, config=config)
        error = "; ".join(state.get("errors") or []) or None
        status = "failed" if error else "done"
        return state
    except Exception as exc:
        error = str(exc)
        raise
    finally:
        close_pool(run_id)
        if not state.get("report_path"):  # otherwise `report` has finished the run
            ledger.finish_run(run_id, status, ledger.run_cost(run_id), error=error)


def run_plan(repo_path: str, settings: Settings,
             targets: list[str] | None = None) -> SnapshotState:
    """The workflow up to the plan."""
    return run_snapshot(repo_path, settings, targets, stop_after_plan=True)
