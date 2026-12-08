"""The change workflow: prepare_change → diff → baseline → replay → intent → update_and_hunt →
triage → report."""

from __future__ import annotations

import time
from functools import partial
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send

from testpulse import ledger
from testpulse.change.verify_change import (
    WORKTREE,
    changed_nodes,
    export_ref,
    file_diffs,
    read_intent,
    reader_inputs,
    replay_suite,
    resolve_ref,
)
from testpulse.config import Settings, get_settings
from testpulse.generate.job import STRUCTURAL
from testpulse.generate.suite_store import load_suite, rehash_suite
from testpulse.kb.code_facts import derive_test_harness
from testpulse.kb.knowledge_base import KnowledgeBase, compute_workspace_id
from testpulse.models import ChangeVerdict
from testpulse.plan.obligations import build_obligations
from testpulse.plan.ranker import is_candidate, rank_targets
from testpulse.prepare.rulebook import build_rulebook, cards_for, load_rulebook
from testpulse.prepare.setup_file import build_setup_file, dummy_env, support_files
from testpulse.prepare.snapshot import assert_outside_repo, create_snapshot, sync_knowledge_base
from testpulse.sandbox.runner import close_pool, get_pool, make_runner
from testpulse.workflow.snapshot_graph import _router, report_node, target_worker, triage_node
from testpulse.workflow.state import ChangeState, TargetTask


def _base_id(workspace_id: str) -> str:
    return f"{workspace_id}_base"


def _kb(state: ChangeState, settings: Settings, side: str) -> KnowledgeBase:
    kb_id = state["workspace_id"] if side == "head" else _base_id(state["workspace_id"])
    return KnowledgeBase(state[f"{side}_dir"], kb_root=settings.kb_dir,
                         qdrant_path=settings.qdrant_path, workspace_id=kb_id)


def _prepare_change(state: ChangeState, settings: Settings) -> dict:
    run_id, repo = state["run_id"], Path(state["repo_path"])
    workspace_id = compute_workspace_id(repo)
    ledger.start_run("change", str(repo), workspace_id, state["profile"], run_id=run_id)
    run_dir = (settings.workspace_dir / "runs" / run_id).resolve()
    base = export_ref(repo, state["base_ref"], run_dir / "base")
    if state["head_ref"] == WORKTREE:
        head = create_snapshot(repo, run_dir / "head")
    else:
        head = export_ref(repo, state["head_ref"], run_dir / "head")
    sync_knowledge_base(base, settings, workspace_id=_base_id(workspace_id))
    kb = sync_knowledge_base(head, settings, workspace_id=workspace_id)
    result = build_setup_file(
        kb, head, lambda: make_runner(None, settings=settings, run_id=run_id),
        _router(run_id, settings), settings)
    update = {"workspace_id": workspace_id, "base_dir": str(base), "head_dir": str(head),
              "snapshot_dir": str(head), "setup_dir": str(result.setup_dir)}
    if not result.ok:
        update["errors"] = [f"setup file failed: {result.error}"]
    return update


def _diff(state: ChangeState, settings: Settings) -> dict:
    base_kb, head_kb = _kb(state, settings, "base"), _kb(state, settings, "head")
    base_dir, head_dir = Path(state["base_dir"]), Path(state["head_dir"])
    changed, affected, removed = changed_nodes(base_kb, base_dir, head_kb, head_dir)
    notes = [f"removed in head: {n}" for n in removed]
    cards = []
    if changed:
        cards = build_rulebook(head_kb, head_dir, _router(state["run_id"], settings), settings)
    callers = [n for n in affected if is_candidate(head_kb.graph, n, cards, head_dir)]
    if len(callers) > settings.max_targets:
        notes.append(f"only {settings.max_targets} of {len(callers)} affected callers were checked")
        callers = callers[: settings.max_targets]
    if not changed:
        notes.append("no function differs between base and head")
    ids = [*changed, *callers]
    targets = rank_targets(head_kb.graph, cards, head_kb.hashes, len(ids), ids,
                           source_root=head_dir) if ids else []
    obligations = {}
    for target in targets:
        items = build_obligations(target, head_dir, cards)
        obligations[target.node_id] = [o.model_dump(mode="json") for o in items]
        ledger.record_target(run_id=state["run_id"], node_id=target.node_id, scope=target.scope,
                             score=target.score, status="planned")
        ledger.record_obligations(state["run_id"], items)
    return {"changed_nodes": changed, "affected_nodes": callers, "notes": notes,
            "diffs": file_diffs(base_dir, head_dir),
            "targets": [t.model_dump(mode="json") for t in targets], "obligations": obligations}


def _task(state: ChangeState, settings: Settings, side: str, target: dict,
          obligations: list[dict], budget: float, mode: str, carry=()) -> TargetTask:
    kb_id = state["workspace_id"] if side == "head" else _base_id(state["workspace_id"])
    return TargetTask(
        run_id=state["run_id"], repo_path=state["repo_path"], workspace_id=state["workspace_id"],
        snapshot_dir=state[f"{side}_dir"], profile=state["profile"],
        setup_dir=state["setup_dir"], target=target, obligations=obligations, budget_usd=budget,
        deadline_ts=state["started_ts"] + settings.run_time_limit_seconds, mode=mode, kb_id=kb_id,
        pool=side, carry=list(carry))


def _structural(obligations: list[dict]) -> list[dict]:
    return [o for o in obligations if o["kind"] in STRUCTURAL]


def _left(state: ChangeState, settings: Settings) -> float:
    return max(0.0, settings.run_budget_usd - ledger.run_cost(state["run_id"]))


def _fan_baseline(state: ChangeState, settings: Settings) -> list[Send] | str:
    """Functions without a saved suite for their base code get one, written on base."""
    if not state.get("targets"):
        return "replay"
    base_kb = _kb(state, settings, "base")
    base_dir = Path(state["base_dir"])
    wanted = []
    for dump in state["targets"]:
        node = dump["node_id"]
        if node not in base_kb.graph:
            continue  # added in head
        saved = load_suite(state["workspace_id"], node, settings)
        if saved is None or saved[1]["ast_hash"] != base_kb.hashes.get(node):
            wanted.append(node)
    if not wanted:
        return "replay"
    cards = load_rulebook(state["workspace_id"], settings)
    targets = rank_targets(base_kb.graph, cards, base_kb.hashes, len(wanted), wanted,
                           source_root=base_dir)
    share = _left(state, settings) / 2 / len(targets)
    return [Send("baseline", _task(
        state, settings, "base", t.model_dump(mode="json"),
        _structural([o.model_dump(mode="json") for o in build_obligations(t, base_dir, cards)]),
        share, "baseline")) for t in targets]


def _baseline(task: TargetTask, settings: Settings) -> dict:
    return {"baseline_results": target_worker(task, settings)["target_results"]}


def _replay(state: ChangeState, settings: Settings) -> dict:
    run_id = state["run_id"]
    notes = [f"{r['node_id']}: no baseline suite ({(r['error'] or r['status'])[:300]})"
             for r in state.get("baseline_results", []) if not r["kept_tests"]]
    notes += [f"{r['node_id']}: {n}" for r in state.get("baseline_results", [])
              for n in r["notes"] if n.startswith("target raised")]
    changes: list[dict] = []
    carry: dict[str, list[dict]] = {}
    suites = [(t, load_suite(state["workspace_id"], t["node_id"], settings))
              for t in state.get("targets", [])]
    suites = [(t, s) for t, s in suites if s is not None]
    if not suites:
        return {"behaviour_changes": [], "carry": {}, "notes": notes}
    tp_setup = (Path(state["setup_dir"]) / "tp_setup.py").read_text(encoding="utf-8")
    head_dir = Path(state["head_dir"])
    env = dummy_env(derive_test_harness(_kb(state, settings, "head").graph, head_dir))
    pools = {side: get_pool(run_id, settings, Path(state[f"{side}_dir"]), support_files(tp_setup),
                            env, side) for side in ("base", "head")}
    runners = {side: pool.acquire() for side, pool in pools.items()}
    try:
        for target, (source, entry) in suites:
            node = target["node_id"]
            result = replay_suite(runners["base"], runners["head"], node, source, entry)
            changes += result.changes
            notes += result.notes
            carry[node] = [t.model_dump(mode="json") for t in result.rule_tests]
            if result.all_pass:
                rehash_suite(state["workspace_id"], node, target["ast_hash"], settings)
    finally:
        for side, pool in pools.items():
            pool.release(runners[side])
    return {"behaviour_changes": changes, "carry": carry, "notes": notes}


def _intent(state: ChangeState, settings: Settings) -> dict:
    changes = state.get("behaviour_changes", [])
    if not changes:
        return {"verdicts": []}
    graph = _kb(state, settings, "head").graph
    cards = load_rulebook(state["workspace_id"], settings)
    by_node = {n: cards_for(n, cards) for n in {*state["changed_nodes"], *state["affected_nodes"]}}
    router = _router(state["run_id"], settings)
    verdicts: list[ChangeVerdict] = []
    for node in dict.fromkeys(c["target"] for c in changes):
        diff, rules = reader_inputs(graph, node, state["changed_nodes"], state["diffs"], by_node)
        verdicts += read_intent(router, state["task_statement"], node,
                                [c for c in changes if c["target"] == node], diff, rules)
    ledger.save_verdicts(state["run_id"], verdicts)
    return {"verdicts": [v.model_dump(mode="json") for v in verdicts]}


def plan_updates(state: ChangeState, settings: Settings) -> list[tuple[dict, str, list, list]]:
    """(target, mode, obligations, rule tests to keep) for the work to do on head.

    A target with a regression or unclear verdict keeps its saved suite: rewriting it would
    lock the new value in. A changed function is also checked against its documented rules."""
    work = []
    for target in state.get("targets", []):
        node = target["node_id"]
        verdicts = {v["verdict"] for v in state.get("verdicts", []) if v["target"] == node}
        changed = node in state["changed_nodes"]
        obligations = state["obligations"][node]
        rules = [o for o in obligations if o["kind"] == "rule"]
        suspect = bool(verdicts & {"regression", "unclear"})
        missing = load_suite(state["workspace_id"], node, settings) is None
        if not suspect and ("intended" in verdicts or (changed and missing)):
            if changed:
                work.append((target, "full", obligations, []))
            else:
                work.append((target, "full", _structural(obligations),
                             state.get("carry", {}).get(node, [])))
        elif changed and rules:
            work.append((target, "hunt", rules, []))
    return work


def _fan_update(state: ChangeState, settings: Settings) -> list[Send] | str:
    work = plan_updates(state, settings)
    if not work:
        return "triage"
    share = _left(state, settings) / len(work)
    return [Send("update_and_hunt", _task(state, settings, "head", target, obligations, share,
                                          mode, carry))
            for target, mode, obligations, carry in work]


def _update_and_hunt(task: TargetTask, settings: Settings) -> dict:
    out = target_worker(task, settings)
    result = out["target_results"][0]
    if task["mode"] == "full" and result["status"] != "error" and result["kept_tests"]:
        out["suite_updates"] = [{
            "target": result["node_id"],
            "reason": f"{len(result['kept_tests'])} tests written on head (intended change or "
                      "no earlier suite)"}]
    return out


def build_change_graph(checkpointer=None, *,
                       settings: Settings | None = None) -> CompiledStateGraph:
    settings = settings or get_settings()
    graph = StateGraph(ChangeState)
    for name, node in (("prepare_change", _prepare_change), ("diff", _diff),
                       ("baseline", _baseline), ("replay", _replay), ("intent", _intent),
                       ("update_and_hunt", _update_and_hunt), ("triage", triage_node),
                       ("report", report_node)):
        graph.add_node(name, partial(node, settings=settings))
    graph.add_edge(START, "prepare_change")
    graph.add_conditional_edges("prepare_change", lambda s: END if s.get("errors") else "diff",
                                ["diff", END])
    graph.add_conditional_edges("diff", partial(_fan_baseline, settings=settings),
                                ["baseline", "replay"])
    graph.add_edge("baseline", "replay")
    graph.add_edge("replay", "intent")
    graph.add_conditional_edges("intent", partial(_fan_update, settings=settings),
                                ["update_and_hunt", "triage"])
    graph.add_edge("update_and_hunt", "triage")
    graph.add_edge("triage", "report")
    graph.add_edge("report", END)
    return graph.compile(checkpointer=checkpointer)


def run_change(repo_path: str, settings: Settings, base_ref: str, head_ref: str,
               task_statement: str, profile: str | None = None,
               run_id: str | None = None) -> ChangeState:
    """Run the workflow, checkpointed under the run id."""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"repository not found: {repo}")
    assert_outside_repo(repo, settings.workspace_dir)
    resolve_ref(repo, base_ref)  # a wrong ref fails before anything is spent
    if head_ref != WORKTREE:
        resolve_ref(repo, head_ref)
    chosen = settings.profile(profile).name
    run_id = run_id or ledger.new_run_id()
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    initial: ChangeState = {
        "run_id": run_id, "repo_path": str(repo), "profile": chosen, "started_ts": time.time(),
        "base_ref": base_ref, "head_ref": head_ref, "task_statement": task_statement,
        "errors": [], "notes": [], "target_results": [], "baseline_results": [],
        "suite_updates": []}
    config = {"configurable": {"thread_id": run_id},
              "max_concurrency": settings.effective_workers()}
    status, error, state = "failed", "interrupted", {}
    try:
        with SqliteSaver.from_conn_string(str(settings.workspace_dir / "checkpoints.db")) as saver:
            state = build_change_graph(saver, settings=settings).invoke(initial, config=config)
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
