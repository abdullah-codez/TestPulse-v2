"""The ledger refuses a damaged file, survives parallel writers and is folded in at the end."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from testpulse import db, ledger
from testpulse.config import settings


def test_a_damaged_ledger_is_moved_aside_with_a_clear_error() -> None:
    path = Path(settings.workspace_dir) / "ledger.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 5000)  # a header over garbage
    with pytest.raises(db.LedgerCorrupt, match="moved to"):
        db.get_engine()
    assert not path.exists()
    assert list(path.parent.glob("ledger.corrupt-*.db"))
    ledger.start_run("snapshot", "repo", "ws", "standard", run_id="fresh")  # a new file starts


def test_parallel_writers_lose_nothing_and_finish_folds_the_log() -> None:
    run_id = ledger.start_run("snapshot", "repo", "ws", "standard")

    def write(n: int) -> None:
        for i in range(40):
            ledger.log_llm_call(run_id=run_id, target=f"t{n}", role="writer", model="m",
                                cache_key=f"{n}-{i}")
            ledger.cache_put(f"{n}-{i}", "m", "x" * 2000)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ledger.finish_run(run_id, "done", 0.0)
    assert ledger.llm_call_counts(run_id) == (240, 0)
    wal = Path(settings.workspace_dir) / "ledger.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0  # the run's rows are in the main file
