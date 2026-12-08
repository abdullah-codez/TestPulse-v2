"""Developer CLI. Subcommands grow with each milestone."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import structlog

from testpulse import ledger
from testpulse.config import get_settings
from testpulse.kb.knowledge_base import compute_workspace_id
from testpulse.llm.router import Budget, LLMRouter
from testpulse.models import Obligation, RuleCard, Target
from testpulse.prepare.rulebook import build_rulebook, load_rulebook, rule_owners
from testpulse.prepare.setup_file import build_setup_file
from testpulse.prepare.snapshot import assert_outside_repo, create_snapshot, sync_knowledge_base
from testpulse.sandbox.runner import make_runner
from testpulse.service import verify_change, verify_snapshot
from testpulse.workflow.snapshot_graph import results_table, run_plan
from testpulse.workspace_lock import WorkspaceBusy, workspace_lock


def _configure_logging(level: str) -> None:
    """Logs go to stderr so stdout stays clean for command output (and, later, MCP)."""
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(level.upper(), logging.INFO)),
        logger_factory=structlog.PrintLoggerFactory(sys.stderr),
    )


def prepare(repo: Path, backend: str | None) -> int:
    settings = get_settings()
    repo = repo.resolve()
    if not repo.is_dir():
        print(f"error: repository not found: {repo}", file=sys.stderr)
        return 2
    assert_outside_repo(repo, settings.workspace_dir)
    run_id = ledger.start_run("prepare", str(repo), compute_workspace_id(repo),
                              settings.default_profile)
    status, error = "failed", None
    try:
        snapshot = create_snapshot(repo, settings.workspace_dir / "runs" / run_id / "snapshot")
        print(f"run: {run_id}")

        kb = sync_knowledge_base(snapshot, settings, workspace_id=compute_workspace_id(repo))
        graph, stats = kb.graph, kb.sync_stats
        routes = sum(1 for _, d in graph.nodes(data=True) if d.get("is_entry_point"))
        print(f"knowledge base: {graph.number_of_nodes()} nodes, {graph.number_of_edges()} edges, "
              f"{routes} routes")
        print(f"files: {stats['reindexed']} reindexed, {stats['skipped']} unchanged, "
              f"{stats['removed']} removed")

        router = LLMRouter(settings, run_id=run_id, budget=Budget(settings.run_budget_usd))
        result = build_setup_file(
            kb, snapshot, lambda: make_runner(backend, settings=settings, run_id=run_id),
            router, settings)
        print(f"setup file: ok={result.ok} cached={result.cached} attempts={result.attempts} "
              f"({result.setup_dir / 'tp_setup.py'})")
        print(f"ORM models: {len(result.models)} ({', '.join(result.models) or 'none found'})")
        if result.error:
            print(f"error:\n{result.error}")
        status, error = ("done", None) if result.ok else ("failed", result.error)
    except Exception as exc:
        error = str(exc)
        print(f"error: {exc}", file=sys.stderr)
    finally:
        cost = ledger.run_cost(run_id)
        sent, hits = ledger.llm_call_counts(run_id)
        ledger.finish_run(run_id, status, cost, error=error)
        print(f"LLM calls: {sent} sent, {hits} from cache, cost ${cost:.4f}")
    return 0 if status == "done" else 1


def _say(text: str = "") -> None:
    """Print even when the Windows console or pipe cannot encode the docs' symbols."""
    encoding = sys.stdout.encoding or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        for symbol, plain in (("→", "->"), ("≥", ">="), ("≤", "<="), ("−", "-")):
            text = text.replace(symbol, plain)
        text = text.encode(encoding, "replace").decode(encoding)
    print(text)


def _llm_summary(run_id: str) -> str:
    sent, hits = ledger.llm_call_counts(run_id)
    return f"LLM calls: {sent} sent, {hits} from cache, cost ${ledger.run_cost(run_id):.4f}"


def _print_cards(cards: list[RuleCard]) -> None:
    location = None
    for card in cards:
        if card.doc_location != location:
            location = card.doc_location
            _say(f"\n{location}")
        _say(f"  {card.rule_id} [{card.layer}] {card.statement}")
        for example in card.examples:
            _say(f"      example: {example.input} → {example.output}")
        links = ", ".join(f"{ln.node_id} ({ln.confidence:.2f})" for ln in card.links)
        _say(f"      links: {links or 'none'}")


def rules(repo: Path) -> int:
    settings = get_settings()
    repo = repo.resolve()
    if not repo.is_dir():
        print(f"error: repository not found: {repo}", file=sys.stderr)
        return 2
    assert_outside_repo(repo, settings.workspace_dir)
    run_id = ledger.start_run("rules", str(repo), compute_workspace_id(repo),
                              settings.default_profile)
    status, error = "failed", None
    try:
        snapshot = create_snapshot(repo, settings.workspace_dir / "runs" / run_id / "snapshot")
        kb = sync_knowledge_base(snapshot, settings, workspace_id=compute_workspace_id(repo))
        router = LLMRouter(settings, run_id=run_id, budget=Budget(settings.run_budget_usd))
        cards = build_rulebook(kb, snapshot, router, settings)
        _say(f"run: {run_id}")
        _print_cards(cards)
        _say(f"\nrule cards: {len(cards)}")
        status = "done"
    except Exception as exc:
        error = str(exc)
        print(f"error: {exc}", file=sys.stderr)
    finally:
        ledger.finish_run(run_id, status, ledger.run_cost(run_id), error=error)
        _say(_llm_summary(run_id))
    return 0 if status == "done" else 1


def plan(repo: Path, targets: str | None, max_targets: int | None, backend: str | None) -> int:
    overrides = {"max_targets": max_targets, "sandbox_backend": backend}
    settings = get_settings().model_copy(
        update={k: v for k, v in overrides.items() if v is not None})
    explicit = [t.strip() for t in (targets or "").split(",") if t.strip()] or None
    try:
        state = run_plan(str(repo), settings, explicit)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _say(f"run: {state['run_id']}")
    if state.get("errors"):
        _say("error:\n" + "\n".join(state["errors"]))
    else:
        _say(f"rule cards: {state['rule_count']}, targets: {len(state['targets'])}")
    for dump in state.get("targets", []):
        target = Target.model_validate(dump)
        route = f"  {target.route}" if target.route else ""
        _say(f"\n{target.node_id}  score {target.score:g}  {target.scope}{route}")
        items = [Obligation.model_validate(o) for o in state["obligations"][target.node_id]]
        for o in items:
            _say(f"  {o.id:<4}{o.kind:<10}{o.detail.removeprefix(o.kind + ' ')}")
        if not items:
            _say("  (no obligations)")
    if state.get("targets"):
        owned = {c.rule_id for c in load_rulebook(state["workspace_id"], settings)
                 if rule_owners(c)}
        planned = {r for dump in state["targets"] for r in dump["rule_ids"]}
        _say(f"\nrules checked by these targets: {len(planned)} of {len(owned)} linked rules"
             " (raise --max to cover more)")
    _say("\n" + _llm_summary(state["run_id"]))
    return 1 if state.get("errors") else 0


def eval_targets(name: str) -> tuple[Path, list[str]]:
    """(app path, targets) of a benchmark. Only these are taken from its answer key."""
    root = Path(__file__).resolve().parents[2]
    key = json.loads((root / "evals" / f"{name}_answer_key.json").read_text(encoding="utf-8"))
    targets = list(key.get("writer_eval_targets")
                   or dict.fromkeys(bug["site"] for bug in key["bugs"]))
    return root / key["app_path"], targets


def snapshot_run(repo: Path | None, targets: str | None, profile: str | None,
                 backend: str | None, eval_name: str | None = None) -> int:
    settings = get_settings()
    if backend:
        settings = settings.model_copy(update={"sandbox_backend": backend})
    explicit = [t.strip() for t in (targets or "").split(",") if t.strip()] or None
    try:
        if eval_name:
            app, explicit = eval_targets(eval_name)
            repo = repo or app
        if repo is None:
            raise ValueError("give a repository path or --eval <name>")
        out = verify_snapshot(str(repo), explicit, profile, settings=settings)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _say(f"run: {out['run_id']}")
    if out["errors"]:
        _say("error:\n" + "\n".join(out["errors"]))
        return 1
    _say(results_table(out["targets"]))
    _say()
    _print_findings(out["findings"])
    _say(f"rule items still open: {sum(t['rules_open'] for t in out['targets'])}")
    _say(f"wall time: {out['seconds']:.0f} s")
    _say(_llm_summary(out["run_id"]))
    _say(f"report: {out['report_path']}")
    return 1 if any(t["status"] == "error" for t in out["targets"]) else 0


def _print_findings(findings: list[dict]) -> None:
    _say(f"findings: {len(findings)}")
    for f in findings:
        _say(f"  [{f['tier']}] {f['target']} breaks {f['rule_id']}: expected {f['expected']}, "
             f"observed {f['observed']}")


def change_run(repo: Path, base: str, head: str, task: str, profile: str | None,
               backend: str | None) -> int:
    settings = get_settings()
    if backend:
        settings = settings.model_copy(update={"sandbox_backend": backend})
    try:
        out = verify_change(str(repo), base, head, task, profile, settings=settings)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _say(f"run: {out['run_id']}")
    if out["errors"]:
        _say("error:\n" + "\n".join(out["errors"]))
        return 1
    _say(f"behaviour changes: {len(out['verdicts'])}")
    for v in out["verdicts"]:
        _say(f"  [{v['verdict']}] {v['target']} / {v['test_name']}: {v['old_value']} -> "
             f"{v['new_value']}")
    for update in out["suite_updates"]:
        _say(f"suite updated: {update['target']}")
    _print_findings(out["findings"])
    _say(f"wall time: {out['seconds']:.0f} s")
    _say(_llm_summary(out["run_id"]))
    _say(f"report: {out['report_path']}")
    return 0


def list_runs_command() -> int:
    for run in ledger.recent_runs(20):
        _say(f"{run['run_id']}  {run['kind']:<8} {run['status']:<8} ${run['cost_usd']:.4f}  "
             f"{run['repo_path']}")
    return 0


def serve() -> int:
    import uvicorn

    from testpulse.api.app import app

    settings = get_settings()
    uvicorn.run(app, host=settings.api_host, port=settings.api_port,
                log_level=settings.log_level.lower())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="testpulse")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="build the knowledge base and test setup files")
    p.add_argument("repo_path", type=Path)
    p.add_argument("--backend", choices=["local", "docker"])
    p = commands.add_parser("rules", help="extract the business rules from the docs")
    p.add_argument("repo_path", type=Path)
    p = commands.add_parser("plan", help="rank targets and list their obligations")
    p.add_argument("repo_path", type=Path)
    p.add_argument("--targets", help="comma-separated node ids instead of ranking")
    p.add_argument("--max", type=int, dest="max_targets")
    p.add_argument("--backend", choices=["local", "docker"])
    p = commands.add_parser("snapshot", help="write protect and rule tests for the targets")
    p.add_argument("repo_path", type=Path, nargs="?")
    p.add_argument("--eval", dest="eval_name", help="benchmark name, e.g. shoplite")
    p.add_argument("--targets", help="comma-separated node ids instead of ranking")
    p.add_argument("--profile", choices=["quick", "standard", "thorough"])
    p.add_argument("--backend", choices=["local", "docker"])
    p = commands.add_parser("change", help="check a change from a base commit to a head")
    p.add_argument("repo_path", type=Path)
    p.add_argument("--base", required=True)
    p.add_argument("--head", default="WORKTREE", help="a commit, or WORKTREE (default)")
    p.add_argument("--task", required=True, help="what the change was meant to do")
    p.add_argument("--profile", choices=["quick", "standard", "thorough"])
    p.add_argument("--backend", choices=["local", "docker"])
    commands.add_parser("runs", help="list recent runs")
    commands.add_parser("serve", help="start the REST API")
    commands.add_parser("mcp", help="start the MCP server on stdio")
    args = parser.parse_args(argv)
    _configure_logging(get_settings().log_level)
    if args.command == "change":
        return change_run(args.repo_path, args.base, args.head, args.task, args.profile,
                          args.backend)
    if args.command == "runs":
        return list_runs_command()
    if args.command == "serve":
        return serve()
    if args.command == "mcp":
        from testpulse.mcp_server import main as run_mcp

        run_mcp()
        return 0
    if args.command == "snapshot":
        return snapshot_run(args.repo_path, args.targets, args.profile, args.backend,
                            args.eval_name)
    try:  # snapshot and change take the workspace lock in service.py
        with workspace_lock(args.command):
            if args.command == "rules":
                return rules(args.repo_path)
            if args.command == "plan":
                return plan(args.repo_path, args.targets, args.max_targets, args.backend)
            return prepare(args.repo_path, args.backend)
    except WorkspaceBusy as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
