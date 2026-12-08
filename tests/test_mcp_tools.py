"""The MCP tools are registered and call the service."""

from __future__ import annotations

import anyio

from testpulse import mcp_server, service


def test_the_four_tools_are_registered_with_their_parameters() -> None:
    tools = {t.name: t for t in anyio.run(mcp_server.mcp.list_tools)}
    assert set(tools) == {"verify_snapshot", "verify_change", "get_findings", "get_suite"}
    schema = getattr(tools["verify_change"], "input_schema", None) or tools["verify_change"].inputSchema
    assert set(schema["required"]) == {"repo_path", "base_ref", "head_ref", "task_statement"}
    assert all(t.description for t in tools.values())


def test_tools_call_the_service_and_keep_stdout_clean(monkeypatch, capsys) -> None:
    def fake_snapshot(repo_path, targets, profile):
        print("a stray library message")
        return {"run_id": "r", "args": [repo_path, targets, profile]}

    monkeypatch.setattr(service, "verify_snapshot", fake_snapshot)
    monkeypatch.setattr(service, "verify_change", lambda *a: {"args": list(a)})
    monkeypatch.setattr(service, "get_findings", lambda run_id: [{"id": run_id}])
    monkeypatch.setattr(service, "get_suite", lambda repo, target: [{"target": target}])

    async def calls():
        return (await mcp_server.verify_snapshot("repo", ["a::b"]),
                await mcp_server.verify_change("repo", "HEAD", "WORKTREE", "task"),
                await mcp_server.get_findings("r1"), await mcp_server.get_suite("repo", "a::b"))

    snapshot, change, findings, suite = anyio.run(calls)
    assert snapshot["args"] == ["repo", ["a::b"], None]
    assert change["args"] == ["repo", "HEAD", "WORKTREE", "task"]
    assert findings == [{"id": "r1"}] and suite == [{"target": "a::b"}]
    assert capsys.readouterr().out == ""
