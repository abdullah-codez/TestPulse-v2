"""prepare → rulebook → plan on mini_app, offline: fake models, hash embeddings, local sandbox."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from test_rulebook import embed, rule_reply
from test_setup_file import BROKEN_SETUP, VALID_SETUP
from test_tools import _bow_embed

from testpulse.config import settings
from testpulse.db import ObligationRow, Run, TargetRow, session_scope
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import LLMRouter
from testpulse.workflow.snapshot_graph import run_plan

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"


@pytest.fixture(autouse=True)
def _offline_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("testpulse.kb.rag.indexer.get_embeddings", embed)
    monkeypatch.setattr("testpulse.kb.rag.embedder.get_embedding", _bow_embed)


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeLLM) -> None:
    monkeypatch.setattr(LLMRouter, "_completion", lambda self: fake)


def test_graph_plans_targets_and_checkpoints_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, FakeLLM({"setup_writer": [VALID_SETUP], "rule_reader": rule_reply}))
    state = run_plan(str(MINI_APP), settings)

    assert not state["errors"] and state["rule_count"] == 2
    ids = [t["node_id"] for t in state["targets"]]
    assert ids[0] == "app/logic.py::order_total" and "app/database.py::get_db" not in ids
    kinds = [o["kind"] for o in state["obligations"]["app/logic.py::order_total"]]
    assert kinds == ["boundary", "branch", "branch", "raise", "rule", "rule"]
    assert (Path(state["setup_dir"]) / "tp_setup.py").exists()

    run_id = state["run_id"]
    with sqlite3.connect(settings.workspace_dir / "checkpoints.db") as conn:
        threads = {row[0] for row in conn.execute("SELECT thread_id FROM checkpoints")}
    assert threads == {run_id}
    with session_scope() as s:
        run = s.get_one(Run, run_id)
        assert (run.kind, run.status) == ("snapshot", "done")
        assert s.query(TargetRow).filter_by(run_id=run_id).count() == len(ids)
        total = sum(len(v) for v in state["obligations"].values())
        assert s.query(ObligationRow).filter_by(run_id=run_id).count() == total


def test_a_failed_setup_file_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_cache", False)
    fake = FakeLLM({"setup_writer": [BROKEN_SETUP] * 3})
    _use(monkeypatch, fake)
    state = run_plan(str(MINI_APP), settings)
    assert state["errors"] and "targets" not in state and len(fake.calls) == 3
    with session_scope() as s:
        assert s.get_one(Run, state["run_id"]).status == "failed"
