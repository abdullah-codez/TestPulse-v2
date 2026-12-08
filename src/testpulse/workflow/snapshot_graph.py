"""The snapshot workflow: prepare → rulebook → plan (M3 adds the target workers)."""

from __future__ import annotations

from functools import partial
from pathlib import Path

import structlog
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.kb.knowledge_base import KnowledgeBase, compute_workspace_id
from testpulse.llm.router import Budget, LLMRouter
from testpulse.plan.obligations import build_obligations
from testpulse.plan.ranker import rank_targets
from testpulse.prepare.rulebook import build_rulebook, load_rulebook
from testpulse.prepare.setup_file import build_setup_file
from testpulse.prepare.snapshot import assert_outside_repo, create_snapshot, sync_knowledge_base
from testpulse.sandbox.runner import make_runner
from testpulse.workflow.state import SnapshotState

logger = structlog.get_logger(__name__)


def _knowledge_base(state: SnapshotState, settings: Settings) -> KnowledgeBase:
    """The knowledge base `prepare` built, loaded from disk."""
    return KnowledgeBase(state["repo_path"], kb_root=settings.kb_dir,
                         qdrant_path=settings.qdrant_path)


def _router(run_id: str, settings: Settings) -> LLMRouter:
    budget = Budget(settings.run_budget_usd, spent_usd=ledger.run_cost(run_id))
    return LLMRouter(settings, run_id=run_id, budget=budget)


def _prepare(state: SnapshotState, settings: Settings) -> dict:
    run_id, repo = state["run_id"], Path(state["repo_path"])
    workspace_id = compute_workspace_id(repo)
    ledger.start_run("snapshot", str(repo), workspace_id, state["profile"], run_id=run_id)
    snapshot = create_snapshot(repo, settings.workspace_dir / "runs" / run_id / "snapshot")
    kb = sync_knowledge_base(repo, settings)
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
    graph.add_edge("plan", END)  # M3: fan out to the target workers unless stop_after_plan
    return graph.compile(checkpointer=checkpointer)


def run_plan(repo_path: str, settings: Settings,
             targets: list[str] | None = None) -> SnapshotState:
    """Run the workflow up to the plan, checkpointed under the run id."""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"repository not found: {repo}")
    assert_outside_repo(repo, settings.workspace_dir)
    run_id = ledger.new_run_id()
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    initial: SnapshotState = {"run_id": run_id, "repo_path": str(repo),
                              "profile": settings.default_profile,
                              "requested_targets": targets, "errors": []}
    config = {"configurable": {"thread_id": run_id}, "max_concurrency": settings.workers}
    status, error = "failed", "interrupted"
    try:
        with SqliteSaver.from_conn_string(str(settings.workspace_dir / "checkpoints.db")) as saver:
            graph = build_snapshot_graph(saver, stop_after_plan=True, settings=settings)
            state = graph.invoke(initial, config=config)
        error = "; ".join(state.get("errors") or []) or None
        status = "failed" if error else "done"
        return state
    except Exception as exc:
        error = str(exc)
        raise
    finally:
        ledger.finish_run(run_id, status, ledger.run_cost(run_id), error=error)
