# TestPulse v2 — Claude Code guide

TestPulse is an autonomous QA platform. It sits beside an AI coding agent (Claude Code,
Antigravity, Cursor), is called over **MCP (stdio)** or a **FastAPI REST API**, and writes, runs
and judges tests for that agent's code. This repo builds **Component 1**: backend testing
(unit, integration, regression) for **Python / FastAPI / SQLite** apps.

This is a rewrite. The first version is https://github.com/abdullah-codez/TestPulse ("v1").
Parts of v1 are ported (`docs/V1_REUSE.md`). v1's pipeline design is replaced and must not be
copied.

## Read this first, every session

1. This file (loaded automatically).
2. `docs/PROGRESS.md`: what earlier sessions finished, decided and left open.
3. `docs/ARCHITECTURE.md`: the design and a worked example. Read it whole once per session.
4. The milestone file you were asked to do: `docs/milestones/M<n>_*.md`. It lists every file,
   function, algorithm, prompt and test for that milestone.
5. `docs/CONTRACTS.md`: names, data models, config, commands, output schemas. Open the
   sections the milestone file points to.

Do not read anything else up front. Open v1 files only when the milestone file says so.

**If the milestone file and another doc disagree, the milestone file wins.** Record the
disagreement in `PROGRESS.md` under "Decisions".

## Tech stack (fixed; do not swap)

| Purpose | Library |
|---|---|
| Outer workflow, fan-out over targets, checkpoint/resume | **LangGraph** (`StateGraph`, `Send`, `langgraph-checkpoint-sqlite`) |
| REST API | **FastAPI** + uvicorn |
| MCP server (stdio) | official **`mcp`** Python SDK (`FastMCP`) |
| Data models, settings | **Pydantic v2**, **pydantic-settings** |
| Run ledger and LLM cache | **SQLAlchemy 2.0** (sync ORM) on SQLite |
| LLM calls | **litellm** |
| Code graph | **tree-sitter** + **networkx** (ported from v1) |
| Vector search | **qdrant-client** local mode, Jina embeddings via API (ported from v1) |
| Logging | **structlog** |
| Sandbox | Docker CLI via `subprocess` (no Docker SDK) |
| Inside the sandbox | pytest, pytest-cov/coverage, pytest-randomly, time-machine, httpx |
| Parsing generated tests | stdlib **`ast`** (never tree-sitter: it crashed on generated code in v1) |

## The one idea everything rests on

Every test needs an **expected value**, and there are only two honest sources:

- **Protect tests:** expected value = what the code does today, recorded by the harness (the
  Writer never types it). They must pass. They are saved and re-run after later changes.
- **Bug-hunting tests:** expected value = a documented business rule, computed by the **blind
  oracle**, an LLM role that never sees the implementation. They may fail; a failure is a
  candidate bug.

## Rules (never break)

1. **Client repo is read-only.** Never write, delete or modify files under the client repo
   path. Work on snapshots under `.testpulse/`. Mutants are applied inside the sandbox only.
2. **Scope:** Python / FastAPI / SQLite backends. No frontend, no other languages.
3. **Generated tests run only in the sandbox.** `docker` backend by default. The `local`
   backend is for TestPulse's own unit tests and dev, chosen explicitly. No silent fallback.
4. **No model names in code.** Models come from `.env`, per role.
5. **The oracle never sees function bodies or observed values.** Enforced by the oracle prompt
   builder's function signature, and by a unit test.
6. **A pinned (bug-hunting) test is never edited after pinning** and never sent to the Writer.
7. **No AI decides "done".** Loops stop on measured signals (coverage, kills, round caps,
   budget), never because a model says it is finished.
8. **Host is Windows 11; TestPulse runs natively** in a `.venv`. Docker is only for the
   sandbox. Use `pathlib`; no shell-only tricks; run subprocesses with argument lists.
9. SQLite with `PRAGMA journal_mode=WAL` and `busy_timeout=5000`. Qdrant local mode, opened
   and closed per operation. Remote embeddings only (no torch on the host).

## How to work (speed and quality balance)

- **Start with a plan** of 10–20 lines mapped to the milestone's acceptance checklist.
- Milestone tasks are marked **Must / Should / Stretch**. Must first, then Should. Stretch only
  if time remains. Aim to finish a milestone in one working session.
- **Done = the acceptance checklist passes.** Then stop. Do not polish, refactor for elegance,
  add unrequested features, or chase coverage of TestPulse itself.
- **Ambiguity:** pick the simplest option that satisfies the checklist, write one line under
  "Decisions" in `PROGRESS.md`, continue. Ask the user only when a choice is hard to undo.
- **A sub-task failing twice with the same approach:** stop, simplify, record it under
  "Known gaps" in `PROGRESS.md`. Do not loop.
- **Port before you write.** Modules listed in `V1_REUSE.md` are copied and adapted, not
  rewritten.
- **Keep code plain:** small modules, functions, Pydantic models and dataclasses. LangGraph only
  for the outer workflow; inner loops are plain Python functions.
- Use the exact names in `CONTRACTS.md` (files, functions, models, config keys, table names).

## Testing TestPulse itself

- `pytest` must pass **offline**: use `FakeLLM` (scripted responses) and the `local` sandbox
  backend. No network in unit tests. Mark tests that need Docker with `@pytest.mark.docker`
  and skip them when Docker is not available.
- Test the logic that is easy to get wrong (AST rewrites, parsers, gates, ladders, graph
  wiring). Skip trivial tests.
- A **live run** on the ShopLite fixture at the end of a milestone is expected when the
  milestone says so. Ask before any run likely to cost more than about $0.50.
- `ruff check .` must pass. Type hints everywhere; no strict type-checker gate.

## End of every session

1. `pytest` and `ruff check .` pass.
2. Update `docs/PROGRESS.md`: milestone status, finished checklist items, decisions, known
   gaps, live-run numbers. Short.
3. Commit (`feat(m3): coverage loop and contribution filter`). Do not push unless asked.

## Commands

```bash
python -m venv .venv
.venv\Scripts\activate                      # Windows; `source .venv/bin/activate` elsewhere
pip install -e ".[dev]"
docker build -f docker/Dockerfile.sandbox -t testpulse/sandbox:latest docker/
pytest
ruff check .
python -m testpulse --help                  # dev CLI (subcommands grow per milestone)
python -m testpulse serve                   # FastAPI (M5)
python -m testpulse mcp                     # MCP stdio server (M5)
```
