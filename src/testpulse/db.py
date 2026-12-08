"""Run ledger and LLM cache: SQLAlchemy 2.0 (sync) on SQLite (CONTRACTS §5)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from testpulse.config import Settings, get_settings


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Run(Base):
    __tablename__ = "runs"
    run_id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str]
    repo_path: Mapped[str]
    workspace_id: Mapped[str]
    profile: Mapped[str]
    status: Mapped[str] = mapped_column(default="running")
    started_at: Mapped[datetime] = mapped_column(default=_now)
    finished_at: Mapped[datetime | None]
    cost_usd: Mapped[float] = mapped_column(default=0.0)
    report_path: Mapped[str | None]
    error: Mapped[str | None]


class TargetRow(Base):
    __tablename__ = "targets"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(index=True)
    node_id: Mapped[str]
    scope: Mapped[str | None]
    score: Mapped[float | None]
    status: Mapped[str | None]
    kept_tests: Mapped[int | None]
    line_coverage: Mapped[float | None]
    mutation_score: Mapped[float | None]
    cost_usd: Mapped[float | None]
    seconds: Mapped[float | None]


class ObligationRow(Base):
    __tablename__ = "obligations"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(index=True)
    target: Mapped[str]
    obligation_id: Mapped[str]
    kind: Mapped[str]
    status: Mapped[str]
    reason: Mapped[str | None]


class LLMCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str | None] = mapped_column(index=True)
    target: Mapped[str | None]
    role: Mapped[str]
    model: Mapped[str]
    cache_key: Mapped[str | None]
    cache_hit: Mapped[bool] = mapped_column(default=False)
    in_tokens: Mapped[int] = mapped_column(default=0)
    out_tokens: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[float] = mapped_column(default=0.0)
    latency_s: Mapped[float] = mapped_column(default=0.0)
    ok: Mapped[bool] = mapped_column(default=True)
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=_now)


class LLMCache(Base):
    __tablename__ = "llm_cache"
    cache_key: Mapped[str] = mapped_column(primary_key=True)
    model: Mapped[str]
    response_text: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=_now)


class SandboxRun(Base):
    __tablename__ = "sandbox_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str | None] = mapped_column(index=True)
    target: Mapped[str | None]
    purpose: Mapped[str]
    n_tests: Mapped[int]
    passed: Mapped[int]
    failed: Mapped[int]
    errors: Mapped[int]
    seconds: Mapped[float]


class MutantRow(Base):
    __tablename__ = "mutants"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(index=True)
    target: Mapped[str]
    mutant_id: Mapped[str]
    line: Mapped[int]
    operator: Mapped[str]
    status: Mapped[str | None]


class SuiteTest(Base):
    __tablename__ = "suite_tests"
    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[str] = mapped_column(index=True)
    node_id: Mapped[str]
    ast_hash: Mapped[str]
    rule_hash: Mapped[str]
    test_name: Mapped[str]
    kind: Mapped[str]
    file_path: Mapped[str]
    created_run: Mapped[str]
    active: Mapped[bool] = mapped_column(default=True)


class FindingRow(Base):
    __tablename__ = "findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(index=True)
    finding_id: Mapped[str]
    tier: Mapped[str]
    target: Mapped[str]
    json: Mapped[str]


class ChangeVerdictRow(Base):
    __tablename__ = "change_verdicts"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(index=True)
    target: Mapped[str]
    test_name: Mapped[str]
    verdict: Mapped[str]
    json: Mapped[str]


_ENGINES: dict[Path, Engine] = {}
_ENGINES_LOCK = threading.Lock()  # parallel LLM calls log to the ledger from several threads


def get_engine(settings: Settings | None = None) -> Engine:
    """One engine per ledger file; tables are created on first use."""
    path = ((settings or get_settings()).workspace_dir / "ledger.db").resolve()
    with _ENGINES_LOCK:
        if path not in _ENGINES:
            path.parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(f"sqlite:///{path.as_posix()}")

            @event.listens_for(engine, "connect")
            def _pragmas(dbapi_conn: Any, _record: Any) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.close()

            Base.metadata.create_all(engine)
            _ENGINES[path] = engine
    return _ENGINES[path]


@contextmanager
def session_scope(settings: Settings | None = None) -> Iterator[Session]:
    session = Session(get_engine(settings), expire_on_commit=False)
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
