"""FastAPI over `service.py` (CONTRACTS §10). Runs start as background tasks.

The API has no authentication and reads whatever repository path it is given, so it binds to
127.0.0.1 by default. Because a web page can reach a local server, requests must name a local
host, which stops DNS rebinding."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from testpulse import ledger, service
from testpulse.config import get_settings

logger = structlog.get_logger(__name__)


class SnapshotRequest(BaseModel):
    repo_path: str
    targets: list[str] | None = None
    profile: str | None = None


class ChangeRequest(BaseModel):
    repo_path: str
    base_ref: str
    head_ref: str = "WORKTREE"
    task_statement: str
    profile: str | None = None


def _in_background(run_id: str, work: Callable[[], object]) -> None:
    try:
        work()
    except Exception as exc:  # noqa: BLE001 - the caller reads the failure from the run
        logger.error("api.run_failed", run_id=run_id, error=str(exc)[:500])
        service.fail_run(run_id, f"{type(exc).__name__}: {exc}")


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    # runs queued by an API process that has stopped will never start
    ledger.fail_runs_with_status("queued", "interrupted: the API process that queued it stopped")
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="TestPulse", lifespan=_lifespan)
    host = get_settings().api_host
    allowed = ["127.0.0.1", "localhost", "testserver"]
    if host not in ("0.0.0.0", "::"):
        allowed.append(host)
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed)

    @app.exception_handler(Exception)
    async def failed(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": f"{type(exc).__name__}: {str(exc)[:500]}"}, status_code=500)

    @app.exception_handler(KeyError)
    async def missing(_: Request, exc: KeyError) -> JSONResponse:
        return JSONResponse({"detail": str(exc).strip("'\"")}, status_code=404)

    @app.exception_handler(ValueError)
    async def invalid(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(FileNotFoundError)
    async def no_repo(_: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.post("/runs/snapshot")
    def start_snapshot(body: SnapshotRequest, tasks: BackgroundTasks) -> dict:
        run_id = service.register_run("snapshot", body.repo_path, body.profile)
        tasks.add_task(_in_background, run_id, lambda: service.verify_snapshot(
            body.repo_path, body.targets, body.profile, run_id=run_id))
        return {"run_id": run_id}

    @app.post("/runs/change")
    def start_change(body: ChangeRequest, tasks: BackgroundTasks) -> dict:
        run_id = service.register_run("change", body.repo_path, body.profile)
        tasks.add_task(_in_background, run_id, lambda: service.verify_change(
            body.repo_path, body.base_ref, body.head_ref, body.task_statement, body.profile,
            run_id=run_id))
        return {"run_id": run_id}

    @app.get("/runs")
    def runs() -> list[dict]:
        return service.list_runs(50)

    @app.get("/runs/{run_id}")
    def run(run_id: str) -> dict:
        return service.get_run(run_id)

    @app.get("/runs/{run_id}/findings")
    def findings(run_id: str) -> list[dict]:
        if service.get_run(run_id)["status"] in ("queued", "running"):
            raise HTTPException(409, "the run is not finished yet")
        return service.get_findings(run_id)

    @app.get("/runs/{run_id}/report", response_class=PlainTextResponse)
    def report(run_id: str) -> PlainTextResponse:
        path = service.get_run(run_id)["report_path"]
        if not path or not Path(path).is_file():
            raise HTTPException(404, "the run has no report")
        return PlainTextResponse(Path(path).read_text(encoding="utf-8"),
                                 media_type="text/markdown")

    @app.get("/suites/{workspace_id}")
    def suites(workspace_id: str) -> list[dict]:
        if not workspace_id.isalnum():
            raise ValueError("a workspace id is letters and digits")
        return service.suite_of_workspace(workspace_id)

    return app


app = create_app()
