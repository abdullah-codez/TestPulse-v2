"""The REST endpoints, with the workflows replaced."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from testpulse import ledger, service
from testpulse.api.app import create_app

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"


def test_a_snapshot_run_is_started_and_read_back(monkeypatch) -> None:
    calls = []

    def fake(repo_path, targets, profile, *, run_id):
        calls.append((repo_path, targets, profile))
        ledger.finish_run(run_id, "done", 0.0)

    monkeypatch.setattr(service, "verify_snapshot", fake)
    client = TestClient(create_app())
    assert client.get("/health").json() == {"status": "ok"}
    run_id = client.post("/runs/snapshot", json={"repo_path": str(MINI_APP),
                                                 "targets": ["a::b"]}).json()["run_id"]
    assert calls == [(str(MINI_APP), ["a::b"], None)]
    assert client.get(f"/runs/{run_id}").json()["status"] == "done"
    assert client.get("/runs").json()[0]["run_id"] == run_id
    assert client.get(f"/runs/{run_id}/findings").json() == []
    assert client.get(f"/runs/{run_id}/report").status_code == 404
    assert client.get("/suites/abc123").json() == []


def test_a_failed_background_run_is_recorded(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("no docker")

    monkeypatch.setattr(service, "verify_change", boom)
    client = TestClient(create_app())
    body = {"repo_path": str(MINI_APP), "base_ref": "HEAD", "task_statement": "x"}
    run_id = client.post("/runs/change", json=body).json()["run_id"]
    run = client.get(f"/runs/{run_id}").json()
    assert (run["kind"], run["status"]) == ("change", "failed") and "no docker" in run["error"]


def test_errors_are_json() -> None:
    client = TestClient(create_app())
    assert client.post("/runs/snapshot", json={"repo_path": "no/such/dir"}).status_code == 400
    bad = {"repo_path": str(MINI_APP), "profile": "huge"}
    assert "unknown profile" in client.post("/runs/snapshot", json=bad).json()["detail"]
    assert client.get("/runs/nope").status_code == 404
    assert client.get("/runs/nope/findings").json() == {"detail": "unknown run: nope"}
    assert client.get("/health", headers={"host": "evil.example"}).status_code == 400
