"""Developer CLI. Subcommands grow with each milestone."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import structlog

from testpulse import ledger
from testpulse.config import get_settings
from testpulse.kb.knowledge_base import compute_workspace_id
from testpulse.llm.router import Budget, LLMRouter
from testpulse.prepare.setup_file import build_setup_file
from testpulse.prepare.snapshot import assert_outside_repo, create_snapshot, sync_knowledge_base
from testpulse.sandbox.runner import make_runner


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

        kb = sync_knowledge_base(repo, settings)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="testpulse")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="build the knowledge base and test setup files")
    p.add_argument("repo_path", type=Path)
    p.add_argument("--backend", choices=["local", "docker"])
    args = parser.parse_args(argv)
    _configure_logging(get_settings().log_level)
    return prepare(args.repo_path, args.backend)


if __name__ == "__main__":
    sys.exit(main())
