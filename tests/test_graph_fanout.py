"""Two targets through the whole graph, offline: fake models, hash embeddings, local sandbox."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_rulebook import embed, rule_reply
from test_setup_file import VALID_SETUP
from test_tools import _bow_embed

from testpulse.config import Settings, settings
from testpulse.db import MutantRow, Run, SuiteTest, TargetRow, session_scope
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import LLMRouter
from testpulse.sandbox import runner
from testpulse.service import verify_snapshot

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"
LOGIC, ROUTE = "app/logic.py::order_total", "app/main.py::get_item"

LOGIC_TESTS = """```python
import pytest
from app.logic import order_total
from tp_helpers import observe


def test_at_limit():
    observe(order_total(100, 10))


@pytest.mark.obligations("O4")
def test_too_many():
    with pytest.raises(ValueError):
        order_total(100, 11)
```"""

ROUTE_TESTS = """```python
import pytest
from tp_helpers import observe
from tp_setup import make_item


def test_found(client, db_session):
    item = make_item(db_session)
    resp = client.get(f"/items/{item.id}")
    observe(resp.status_code)
    observe(resp.json())


@pytest.mark.obligations("O3")
def test_missing(client):
    resp = client.get("/items/999")
    observe(resp.status_code)
```"""


def _writer(request: dict) -> str:
    return LOGIC_TESTS if f"node id: {LOGIC}" in request["messages"][1]["content"] else ROUTE_TESTS


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("testpulse.kb.rag.indexer.get_embeddings", embed)
    monkeypatch.setattr("testpulse.kb.rag.embedder.get_embedding", _bow_embed)
    monkeypatch.setattr(Settings, "effective_workers", lambda self: 2)
    fake = FakeLLM({"setup_writer": [VALID_SETUP], "rule_reader": rule_reply, "writer": _writer,
                    "equiv_judge": lambda _request: '{"equivalent": false, "reason": "differs"}'})
    monkeypatch.setattr(LLMRouter, "_completion", lambda self: fake)


def test_two_targets_run_in_parallel_and_the_pool_is_closed() -> None:
    out = verify_snapshot(str(MINI_APP), [LOGIC, ROUTE], settings=settings)

    rows = {t["node_id"]: t for t in out["targets"]}
    assert set(rows) == {LOGIC, ROUTE} and not out["errors"]
    for row in rows.values():
        assert row["status"] == "done", row["error"]
        assert row["obligations_open"] == 0 and row["line_coverage"] == 1.0
        assert row["tests_kept"] == 2
    assert rows[LOGIC]["mutation_score"] == 1.0
    assert not runner._POOLS
    assert "| app/main.py::get_item | integration |" in Path(out["report_path"]).read_text(
        encoding="utf-8")
    with session_scope() as s:
        run = s.get_one(Run, out["run_id"])
        assert run.status == "done" and run.report_path == out["report_path"]
        stored = s.query(TargetRow).filter_by(run_id=out["run_id"]).all()
        assert sorted(t.status for t in stored) == ["done", "done"]
        assert s.query(MutantRow).filter_by(run_id=out["run_id"]).count()
        assert s.query(SuiteTest).filter_by(active=True).count() == 4


def test_a_broken_target_is_an_error_result_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    from testpulse.workflow import snapshot_graph

    def explode(job):
        raise RuntimeError("boom")

    monkeypatch.setattr(snapshot_graph, "protect_target", explode)
    out = verify_snapshot(str(MINI_APP), [LOGIC], settings=settings)
    assert out["targets"][0]["status"] == "error" and "boom" in out["targets"][0]["error"]
    assert not runner._POOLS
    with session_scope() as s:
        assert s.get_one(Run, out["run_id"]).status == "failed"
