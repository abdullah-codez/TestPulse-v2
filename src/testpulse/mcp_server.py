"""MCP server over stdio (CONTRACTS §11). stdout carries the protocol: everything else,
logs included, goes to stderr."""

from __future__ import annotations

import contextlib
import sys
from functools import partial

import anyio

from testpulse import service

try:  # mcp 2.x renamed FastMCP to MCPServer; the tool API used here is the same
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

mcp = FastMCP("testpulse")


async def _call(function, *args) -> object:
    """Run the blocking work in a thread, so the server keeps answering; stray prints from
    libraries must not reach the protocol stream."""
    def work():
        with contextlib.redirect_stdout(sys.stderr):
            return function(*args)

    return await anyio.to_thread.run_sync(work)


@mcp.tool()
async def verify_snapshot(repo_path: str, targets: list[str] | None = None,
                          profile: str | None = None) -> dict:
    """Test a Python / FastAPI / SQLite backend as it is now and report likely bugs.

    Writes and runs tests in a sandbox, checks the code against the business rules in its docs,
    and saves a regression suite. Each finding has a tier (confirmed, high, medium,
    needs_decision), the rule it breaks, expected and observed values and a runnable test.
    Takes several minutes (about 10 for ten functions) and costs a few cents in model calls.
    The repository is only read.

    repo_path: absolute path of the repository.
    targets: function ids such as "app/services/pricing.py::tax_cents"; omit to test the
        riskiest functions.
    profile: quick, standard (default) or thorough.
    """
    return await _call(partial(service.verify_snapshot, repo_path, targets, profile))


@mcp.tool()
async def verify_change(repo_path: str, base_ref: str, head_ref: str, task_statement: str) -> dict:
    """Check a code change you made: what behaves differently, and whether the task asked for it.

    Re-runs saved tests from before the change on the new code and labels every changed value
    intended, regression or unclear; also checks the changed functions against the documented
    rules. Takes a few minutes. The repository is only read.

    repo_path: absolute path of a git repository (or a folder inside one).
    base_ref: the commit before the change, for example "HEAD".
    head_ref: the commit after it, or "WORKTREE" for the uncommitted working tree.
    task_statement: what the change was meant to do, in a sentence or two.
    """
    return await _call(service.verify_change, repo_path, base_ref, head_ref, task_statement)


@mcp.tool()
async def get_findings(run_id: str) -> list[dict]:
    """The findings of an earlier run, by its run_id. Returns at once."""
    return await anyio.to_thread.run_sync(service.get_findings, run_id)


@mcp.tool()
async def get_suite(repo_path: str, target: str | None = None) -> list[dict]:
    """The regression tests saved for a repository (or one function of it). Returns at once."""
    return await anyio.to_thread.run_sync(service.get_suite, repo_path, target)


def main() -> None:
    mcp.run()
