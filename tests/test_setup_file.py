from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from testpulse.config import settings
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import LLMRouter
from testpulse.prepare.setup_file import (
    build_setup_file,
    dummy_env,
    factory_name,
    smoke_test_source,
)
from testpulse.prepare.snapshot import (
    ClientRepoError,
    create_snapshot,
    sync_knowledge_base,
)
from testpulse.sandbox.runner import LocalSandbox

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"

VALID_SETUP = '''```python
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models import Item

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(engine)


@pytest.fixture
def db_session():
    with Session(engine) as session:
        yield session
        session.rollback()
        for table in reversed(Base.metadata.sorted_tables):
            session.execute(table.delete())
        session.commit()


@pytest.fixture
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    yield TestClient(app)
    app.dependency_overrides.clear()


def make_item(db, **overrides):
    item = Item(**{"name": "widget", "price_cents": 100, "stock": 5, **overrides})
    db.add(item)
    db.commit()
    db.refresh(item)
    return item
```'''
BROKEN_SETUP = "```python\nfrom app.models import DoesNotExist\n```"


def _embed(texts: list[str]) -> list[list[float]]:
    return [[b / 255 for b in hashlib.sha256(t.encode()).digest()] for t in texts]


@pytest.fixture
def prepared(tmp_path: Path):
    snapshot = create_snapshot(MINI_APP, tmp_path / "snapshot")
    return sync_knowledge_base(MINI_APP, settings, embedder_fn=_embed), snapshot


def _build(prepared, fake: FakeLLM):
    kb, snapshot = prepared
    return build_setup_file(kb, snapshot, LocalSandbox, LLMRouter(settings, completion_fn=fake),
                            settings)


def test_valid_setup_is_accepted_then_cached(prepared) -> None:
    fake = FakeLLM({"setup_writer": [VALID_SETUP]})
    first = _build(prepared, fake)
    assert first.ok and first.attempts == 1 and not first.cached, first.error
    assert (first.setup_dir / "tp_setup.py").read_text(encoding="utf-8") == first.tp_setup
    second = _build(prepared, fake)
    assert second.ok and second.cached and len(fake.calls) == 1


def test_broken_setup_gets_a_repair_round(prepared) -> None:
    fake = FakeLLM({"setup_writer": [BROKEN_SETUP, VALID_SETUP]})
    result = _build(prepared, fake)
    assert result.ok and result.attempts == 2, result.error
    repair = fake.calls[1]["messages"][1]["content"]
    assert "PREVIOUS FILE:" in repair and "DoesNotExist" in repair.split("ERROR:")[1]


def test_gives_up_after_the_repair_cap(prepared, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_cache", False)
    fake = FakeLLM({"setup_writer": [BROKEN_SETUP] * 3})
    result = _build(prepared, fake)
    assert not result.ok and result.attempts == 3 and result.error
    assert not (result.setup_dir / "tp_setup.py").exists()


def test_second_sync_skips_parsing_and_embedding(prepared) -> None:
    def forbidden(_texts):
        raise AssertionError("unchanged files must not be embedded again")

    kb = sync_knowledge_base(MINI_APP, settings, embedder_fn=forbidden)
    assert kb.sync_stats["rebuilt"] is False and kb.sync_stats["reindexed"] == 0
    assert kb.sync_stats["skipped"] > 0


def test_workspace_inside_the_client_repo_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    with pytest.raises(ClientRepoError):
        create_snapshot(repo, repo / ".testpulse" / "snapshot")


def test_snapshot_leaves_out_databases_and_env_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("main.py", ".env", "shop.db"):
        (repo / name).write_text("x", encoding="utf-8")
    snapshot = create_snapshot(repo, tmp_path / "snap")
    assert [p.name for p in snapshot.iterdir()] == ["main.py"]


def test_factory_names_smoke_source_and_dummy_env() -> None:
    assert factory_name("OrderItem") == "make_order_item"
    assert factory_name("APIKey") == "make_api_key"
    assert re.search(r"row = make_order_item\(db_session\)", smoke_test_source(["OrderItem"]))
    env = dummy_env({"env_vars_read": "DATABASE_URL, APP_SECRET_KEY, TOKEN_EXPIRE_MINUTES"})
    assert list(env) == ["APP_SECRET_KEY"]


def test_changed_kb_code_forces_a_rebuild(prepared, monkeypatch: pytest.MonkeyPatch) -> None:
    from testpulse.prepare import snapshot

    monkeypatch.setattr(snapshot, "_kb_code_version", lambda: "a-newer-graph-builder")
    kb = sync_knowledge_base(MINI_APP, settings, embedder_fn=_embed)
    assert kb.sync_stats["rebuilt"] is True
