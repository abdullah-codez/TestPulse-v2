# TestPulse v2

Autonomous QA for Python / FastAPI / SQLite backends. See `CLAUDE.md` and `docs/`.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
copy .env.example .env   # then fill in the two keys
docker build -f docker/Dockerfile.sandbox -t testpulse/sandbox:latest docker/
python -m testpulse prepare fixtures/shoplite
```

## Using it

```powershell
python -m testpulse snapshot <repo>                      # test the code as it is
python -m testpulse change <repo> --base HEAD --task "what the change should do"
python -m testpulse runs                                  # recent runs
python -m testpulse serve                                 # REST API on 127.0.0.1:8000
```

Every run writes `report.md` and `findings.json` under `.testpulse/runs/<run_id>/`. The
repository under test is only read.

`.env` and `.testpulse/` are taken from the TestPulse folder itself, wherever the command is
started; set `TESTPULSE_HOME` to use another folder.

One process at a time works on a workspace: a run (CLI, API or MCP), `prepare`, `rules`,
`plan` and `evals/score.py` hold `.testpulse/workspace.lock`, and a second one stops at once
with "workspace ... is in use". Every Claude Code session starts its own MCP server; to run
two at once, give each its own `TESTPULSE_HOME`.

In a git repository only the files git keeps are copied (tracked, plus untracked files that
`.gitignore` does not exclude); `.env*` and database files are always left out.

## MCP server (Claude Code and other agents)

Register it once with Claude Code, using the full path of this checkout's Python. On this
machine:

```powershell
claude mcp add testpulse -- "C:\Users\ADVANCE COMPUTERS\Desktop\testpulse-v2\.venv\Scripts\python.exe" -m testpulse mcp
```

For other MCP clients:

```json
{
  "mcpServers": {
    "testpulse": {
      "command": "<testpulse folder>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "testpulse", "mcp"]
    }
  }
}
```

Tools: `verify_snapshot`, `verify_change`, `get_findings`, `get_suite`. The first two take
minutes. If your client gives up first, raise its tool timeout (Claude Code: the
`MCP_TOOL_TIMEOUT` environment variable, in milliseconds); the run id is in
`python -m testpulse runs`.

## REST API

`POST /runs/snapshot {repo_path, targets?, profile?}` and
`POST /runs/change {repo_path, base_ref, head_ref, task_statement}` return `{run_id}` at once.
Then `GET /runs/{id}`, `/runs/{id}/findings`, `/runs/{id}/report`; also `GET /runs`,
`/suites/{workspace_id}`, `/health`. There is no authentication: keep it on localhost.
