"""One TestPulse process at a time per workspace.

The run lock in `service.py` only orders runs inside one process. The CLI, the REST API and
every MCP server (Claude Code starts one per session) are separate processes that share the
ledger, the vector store and the checkpoints, so a run also holds this file lock.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import portalocker

from testpulse.config import Settings, get_settings


class WorkspaceBusy(RuntimeError):
    """Another process is running something on the same workspace."""


_STATE = threading.Lock()
_held: dict[Path, int] = {}  # workspace -> nesting depth in this process


def _describe(info_path: Path) -> str:
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "another process"
    return f"process {info.get('pid')} ({info.get('purpose')}, since {info.get('since')})"


@contextmanager
def workspace_lock(purpose: str, settings: Settings | None = None) -> Iterator[None]:
    """Hold the workspace for one command or run. Raises `WorkspaceBusy` at once (never
    waits) when another process holds it; re-entrant inside one process."""
    settings = settings or get_settings()
    workspace = Path(settings.workspace_dir).resolve()
    with _STATE:
        if _held.get(workspace):
            _held[workspace] += 1
            nested = True
        else:
            nested = False
    if nested:
        try:
            yield
        finally:
            with _STATE:
                _held[workspace] -= 1
        return

    workspace.mkdir(parents=True, exist_ok=True)
    lock_path, info_path = workspace / "workspace.lock", workspace / "workspace.lock.json"
    handle = open(lock_path, "a+", encoding="utf-8")  # noqa: SIM115 - held until the end
    try:
        portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
    except portalocker.LockException:
        handle.close()
        raise WorkspaceBusy(
            f"the TestPulse workspace {workspace} is in use by {_describe(info_path)}. "
            "Wait for it to finish, or give this process its own workspace with "
            "TESTPULSE_HOME or TESTPULSE_WORKSPACE_DIR.") from None
    with _STATE:
        _held[workspace] = 1
    try:
        info_path.write_text(json.dumps({"pid": os.getpid(), "purpose": purpose,
                                         "since": time.strftime("%Y-%m-%d %H:%M:%S")}),
                             encoding="utf-8")
        _fail_orphaned_runs()
        yield
    finally:
        with _STATE:
            _held.pop(workspace, None)
        with suppress(OSError):
            info_path.unlink(missing_ok=True)
        portalocker.unlock(handle)
        handle.close()


def _fail_orphaned_runs() -> None:
    """A run still marked `running` when nobody holds the workspace lost its process."""
    from testpulse import ledger  # the ledger opens the database; import it only when needed

    ledger.fail_runs_with_status("running", "interrupted: the process running it stopped")
