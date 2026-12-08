from __future__ import annotations

import re

from sqlalchemy import select, text

from testpulse import ledger
from testpulse.db import LLMCall, Run, get_engine, session_scope


def test_run_start_and_finish() -> None:
    run_id = ledger.start_run("prepare", "/repo", "abc123", "standard")
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", run_id)
    ledger.finish_run(run_id, "done", 0.01)
    with session_scope() as s:
        run = s.get_one(Run, run_id)
        assert run.status == "done" and run.finished_at is not None and run.cost_usd == 0.01


def test_llm_call_logging_counts_and_cost() -> None:
    ledger.log_llm_call(run_id="r1", role="writer", model="m", cost_usd=0.25)
    ledger.log_llm_call(run_id="r1", role="writer", model="m", cache_hit=True)
    assert ledger.llm_call_counts("r1") == (1, 1)
    assert ledger.run_cost("r1") == 0.25
    with session_scope() as s:
        assert len(s.scalars(select(LLMCall)).all()) == 2


def test_cache_put_get_and_wal() -> None:
    assert ledger.cache_get("k") is None
    ledger.cache_put("k", "m", "first")
    ledger.cache_put("k", "m", "second")
    assert ledger.cache_get("k") == "second"
    with get_engine().connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 5000
