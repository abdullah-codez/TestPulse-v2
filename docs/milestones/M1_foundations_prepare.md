# M1 — Foundations + Prepare

**Goal:** build what every later milestone stands on: the project skeleton, the ported
knowledge base, config, ledger, LLM router, the warm sandbox, and the test setup files. At the
end, `python -m testpulse prepare fixtures/shoplite` builds the knowledge base and produces an
accepted `tp_setup.py` whose smoke test passes in the sandbox.

**Read:** `docs/V1_REUSE.md` (this milestone does most of the porting) · ARCHITECTURE §3
(prepare), §10, §12 · CONTRACTS §1, §2, §5, §6, §7, §8 (observe file).

**Not in this milestone:** Rule Book, LangGraph graph, ranking, Writer, coverage parsing,
mutants, FastAPI, MCP.

---

## Task 1 — Project skeleton (Must)

Create:

- `pyproject.toml`:
  - Python `>=3.11`, package in `src/`.
  - Dependencies: `pydantic>=2.7`, `pydantic-settings>=2.3`, `sqlalchemy>=2.0.30`,
    `litellm>=1.40`, `langgraph>=0.2`, `langgraph-checkpoint-sqlite>=1.0`, `fastapi>=0.115`,
    `uvicorn[standard]>=0.30`, `httpx>=0.27`, `mcp>=1.0`, `tree-sitter>=0.23`,
    `tree-sitter-python>=0.23`, `networkx>=3.3`, `qdrant-client>=1.10`, `structlog>=24.2`.
  - Dev extra: `pytest>=8.2`, `pytest-cov>=5`, `coverage>=7.5`, `pytest-randomly>=3.15`,
    `time-machine>=2.14`, `ruff>=0.5`.
  - Ruff config from v1 (line length 100, rules E F I UP B SIM, ignore E501 B008).
  - pytest `norecursedirs` must include `fixtures` so the client apps' tests are never
    collected, and a marker `docker: needs a running Docker daemon`.
- `.env.example`: exactly CONTRACTS §6.
- `.gitignore`: `.venv`, `.env`, `.testpulse/`, `__pycache__`, `*.egg-info`.
- The `src/testpulse/` tree from CONTRACTS §1. Create only the M1 modules; leave later ones
  for their milestones.
- `__main__.py`: argparse with subcommand `prepare <repo_path>`. Later milestones add more.
- Copy ShopLite: v1 `tests/fixtures/ecommerce_app/` → `fixtures/shoplite/`, and v1
  `evals/ecommerce_app/answer_key.json` → `evals/shoplite_answer_key.json`. Update the
  answer key's `app_path` to `fixtures/shoplite`.
- `tests/fixtures/mini_app/`: a tiny FastAPI + SQLAlchemy (sync) + SQLite app for fast unit
  tests:
  - `app/database.py` with `Base`, `engine` from `DATABASE_URL`, and a `get_db()` generator;
  - `app/models.py` with one model `Item(id, name, price_cents, stock)`;
  - `app/main.py` with `app = FastAPI()`, `GET /items/{id}` and `POST /items`;
  - `app/logic.py` with one function containing an `if`, a comparison against a constant and a
    `raise`;
  - `docs/rules.md` with two rules, one with a worked example.

  Keep it under 120 lines total.

## Task 2 — Port the knowledge base (Must)

Follow the "Port" table in `V1_REUSE.md` for `graph/`, `rag/`, `knowledge_base.py`,
`code_facts.py` and `planner_tools.py` → `kb/tools.py`. Adapt imports and config only. Port the
matching v1 unit tests (`test_graph*.py`, `test_rag*.py`, `test_planner_tools.py`, the code-facts
parts of `test_writer_kb.py`), fix their imports, and make them pass offline (v1 tests use a
deterministic bag-of-words embedder; keep that).

## Task 3 — Config, db, ledger (Must)

- `config.py`: exactly CONTRACTS §6. `models_for(role)` raises a clear error if the role's
  env var is empty. `effective_workers()`: use `os.cpu_count()`, and read free RAM via
  `psutil` if installed, else ignore RAM.
- `db.py`: SQLAlchemy 2.0 declarative models for every table in CONTRACTS §5,
  `get_engine(settings)` (cached per path, WAL and busy timeout via a `connect` event listener),
  and `session_scope()`.
- `ledger.py`: the functions listed in CONTRACTS §5. `start_run` generates the `run_id` format
  from CONTRACTS §2.

## Task 4 — LLM router (Must)

Files: `llm/registry.py`, `llm/router.py`, `llm/fake.py`, `llm/prompts.py`.

```python
# registry.py
@dataclass(frozen=True)
class ModelCapabilities:
    tool_calls: bool = True
    json_mode: bool = True
    max_output_tokens: int = 8000
    reasoning_on_params: dict = field(default_factory=dict)    # extra kwargs when role wants reasoning
    reasoning_off_params: dict = field(default_factory=dict)   # extra kwargs when role wants it off
    price_in_per_m: float | None = None    # USD, fallback when litellm cannot price
    price_out_per_m: float | None = None

CAPABILITIES: dict[str, ModelCapabilities] = {...}  # fill for the DeepSeek slugs you use
ROLE_REASONING = {"setup_writer": True, "rule_reader": True, "writer": False, "oracle": True,
                  "equiv_judge": False, "triage_judge": True, "change_reader": True}
ROLE_MAX_OUTPUT = {"writer": 8000, "setup_writer": 12000, "rule_reader": 16000,
                   "oracle": 8000, "equiv_judge": 2000, "triage_judge": 6000, "change_reader": 8000}
def capabilities_for(model: str) -> ModelCapabilities  # unknown model -> ModelCapabilities()
```

Check DeepSeek's API docs for how to switch reasoning ("thinking") on and off for the model you
use, and put those kwargs in the registry. If there is no switch, leave both dicts empty and
record that in PROGRESS.

```python
# router.py
class BudgetExceeded(RuntimeError): ...
class LLMError(RuntimeError): ...

@dataclass
class Budget:
    limit_usd: float
    spent_usd: float = 0.0
    def check(self) -> None   # raise BudgetExceeded if spent >= limit

class LLMRouter:
    def __init__(self, settings, *, run_id: str | None = None, target: str | None = None,
                 budget: Budget | None = None, completion_fn=None): ...
        # completion_fn defaults to litellm.completion; tests pass FakeLLM()
    def complete_text(self, role: str, messages: list[dict], *, tools: list[dict] | None = None,
                      tool_handler: Callable[[str, str], str] | None = None,
                      max_tool_calls: int = 6) -> str
    def complete_code(self, role: str, messages: list[dict], **kw) -> str      # largest ```python block
    def complete_structured(self, role: str, messages: list[dict], schema: type[T]) -> T
```

Behaviour:

1. **Models:** `settings.models_for(role)`, tried in order. On rate limit, timeout,
   connection error or 5xx, retry the same model once with backoff (1 s, 2 s), then move to the
   next model. On an auth error, raise immediately.
2. **Request kwargs:** `timeout`; `max_tokens = min(ROLE_MAX_OUTPUT[role], caps.max_output_tokens)`;
   plus the reasoning params for the role. No JSON mode when tools are passed.
3. **Tool loop** (`complete_text` with tools): when the response has tool calls, call
   `tool_handler(name, arguments_json)`, append the results as tool messages and call again. At
   most `max_tool_calls`; after that, send `tool_choice="none"`. Port v1's message handling,
   including echoing `reasoning_content` back.
4. **Cache:** if `TESTPULSE_LLM_CACHE` is true and there are no tools, the key is
   `sha256(json.dumps({"model", "messages", "max_tokens", "params"}, sort_keys=True))`. A hit
   returns the cached text and logs a call with `cache_hit=True` and cost 0. Store only
   successful responses.
5. **Cost:** `litellm.completion_cost(response)`. If that fails, use the registry prices;
   otherwise 0 with a warning. Add the cost to `budget.spent_usd`.
6. **Budget:** `budget.check()` before every non-cached call.
7. **Logging:** one `llm_calls` row per attempt, with run_id, target, role, model, cache_key,
   cache_hit, tokens, cost, latency, ok, error.
8. **`complete_structured`:**
   - strip code fences (v1 `clean_json_code_fences`), then `schema.model_validate_json`;
   - on a validation error, send one repair turn ("Your JSON did not validate: <error>. Reply
     with corrected JSON only.");
   - if it still fails, try the next model; if all fail, raise `LLMError`.
9. **`complete_code`:** returns the largest ```python block, or the whole text if there is no
   fence. If the result does not parse with `ast.parse`, send one repair turn with the
   `SyntaxError` message.

```python
# fake.py
class FakeLLM:
    """Callable used as completion_fn. Returns scripted responses per role, in order."""
    def __init__(self, script: dict[str, list[str | dict]]): ...
    def __call__(self, **kwargs) -> Any: ...   # returns an object shaped like a litellm
                                               # ModelResponse: .choices[0].message.content,
                                               # .choices[0].message.tool_calls, .usage
```

The role is read from a `metadata={"role": role}` kwarg that the router always passes. A dict
script item may hold `tool_calls`. An exhausted script raises `AssertionError("FakeLLM: no
response left for <role>")`.

`prompts.py`: `load_prompt(name)` reads `src/testpulse/prompts/<name>.md`;
`render(name, **fields)` uses `str.format_map` (escape literal braces in prompt files as
`{{ }}`).

## Task 5 — Sandbox (Must)

`sandbox/runner.py` implements CONTRACTS §7 **except coverage and mutants** (M3 adds them;
leave `NotImplementedError` stubs). `sandbox/results.py` is v1's file, ported.

`run_tests` steps:

1. Clear `/work/tests` and `/work/out`.
2. Write the support files and `files`.
3. Run pytest with the flags in CONTRACTS §7.
4. Read `junit.xml` and parse it with `results.parse_results`.
5. If `observe=True`, read `observed.jsonl` into `RunResult.observed` (test name → list of
   `repr` strings, ordered by `index`). Keep the `ok` flags too: a test with any `ok=false`
   entry is reported through `RunResult.observed_errors: dict[str, str]` (add this field).
6. Fill `exit_code`, `duration_s`, and `log_tail` (last 60 lines of stdout and stderr).
7. Log a `sandbox_runs` row (purpose passed as a kwarg, default `"run"`).

On timeout: kill pytest (`pkill -f pytest` in docker; process kill locally) and mark every
test without a result as `failure_kind="timeout"`.

`SandboxPool(run_id, settings, snapshot_dir, support_files)`: `acquire()` starts a runner
lazily up to `effective_workers()`; `release(runner)`; `close()`. Keep pools in
`_POOLS: dict[str, SandboxPool]`, with `get_pool(run_id)` and `close_pool(run_id)`.

`docker/Dockerfile.sandbox`: start from v1's file. Base image `python:3.12-slim`. Pin and
add: `coverage`, `pytest-cov`, `pytest-randomly`, `time-machine`, `hypothesis`, `sqlmodel`,
`fastapi`, `httpx`, `sqlalchemy`, `pydantic`, `pydantic-settings`, `python-multipart`, `pyjwt`,
`passlib`, `bcrypt`, `email-validator`. Check ShopLite's imports and add whatever it needs.
Command: `sleep infinity`.

## Task 6 — Snapshot + KB sync (Must)

```python
# prepare/snapshot.py
def create_snapshot(repo_path: Path, dest: Path) -> Path        # port v1 create_snapshot
def sync_knowledge_base(repo_path: Path, settings) -> KnowledgeBase
    # builds/updates the KB for repo_path; v1's KnowledgeBase already skips unchanged chunks
    # by hash. Also compare file hashes with the previous manifest and skip the graph rebuild
    # when nothing changed. Return the KB.
```

Never write under `repo_path`. The KB lives under `.testpulse/kb/<workspace_id>/` and
`.testpulse/qdrant/`.

## Task 7 — Test setup files (Must)

`prepare/setup_file.py`:

```python
FIXED_CONFTEST: str     # exact text below
FIXED_HELPERS: str      # exact text below

@dataclass
class SetupResult:
    ok: bool
    setup_dir: Path        # .testpulse/setup/<workspace_id>/
    tp_setup: str          # source
    attempts: int
    error: str | None = None
    cached: bool = False

def support_files(tp_setup_source: str) -> dict[str, str]:
    return {"conftest.py": FIXED_CONFTEST, "tp_helpers.py": FIXED_HELPERS, "tp_setup.py": tp_setup_source}

def build_setup_file(kb: KnowledgeBase, snapshot_dir: Path, runner_factory, router: LLMRouter,
                     settings, *, max_repairs: int = 2) -> SetupResult
```

`FIXED_HELPERS` (use exactly):

```python
"""TestPulse helpers. Fixed file; do not edit."""
import ast
import json
import os

_ALLOWED = (int, float, str, bool, type(None), list, tuple, dict)
_COUNTERS: dict[str, int] = {}


def _is_literal(value) -> bool:
    try:
        return ast.literal_eval(repr(value)) == value
    except Exception:
        return False


def observe(value):
    """Record today's value. Rewritten into an assert by TestPulse after the observe-run."""
    path = os.environ.get("TESTPULSE_OBSERVE_FILE")
    if not path:
        raise RuntimeError("observe() called outside observe mode")
    current = os.environ.get("PYTEST_CURRENT_TEST", "")
    test = current.split("::")[-1].split(" ")[0].split("[")[0]
    index = _COUNTERS.get(test, 0)
    _COUNTERS[test] = index + 1
    ok = isinstance(value, _ALLOWED) and _is_literal(value)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"test": test, "index": index, "repr": repr(value), "ok": ok}) + "\n")
```

`FIXED_CONFTEST` (use exactly):

```python
"""TestPulse conftest. Fixed file; do not edit."""
from datetime import datetime, timezone

import pytest

from tp_setup import *  # noqa: F401,F403  (fixtures and factories)

FROZEN_NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


def pytest_configure(config):
    config.addinivalue_line("markers", "obligations(*ids): checklist items this test proves")


@pytest.fixture(autouse=True)
def frozen_clock(time_machine):
    time_machine.move_to(FROZEN_NOW, tick=False)
    yield
```

**Algorithm for `build_setup_file`:**

1. **Inputs:**
   - `facts = code_facts.derive_test_harness(G, snapshot_dir)` (app object, db dependency, ORM
     base, ORM models, env vars);
   - the source of the modules defining the ORM models and the db dependency (cap 400 lines
     each);
   - whether an auth dependency exists (a `Depends(...)` provider whose name contains
     `current_user`, `auth` or `token`), and its source if so.
2. **Cache:** `inputs_hash = sha256(those sources + facts)`. If
   `.testpulse/setup/<workspace_id>/inputs_hash.txt` matches and `tp_setup.py` exists, return
   it with `cached=True`.
3. **Smoke test, plain code:** `test_tp_smoke.py` imports every factory from `tp_setup`. One
   test, `test_factories`, calls each `make_<model>(db_session)` and asserts the returned
   object's `id` is not None. One test, `test_client`, asserts
   `client.get("/openapi.json").status_code == 200`.

   Factory names: `make_` + snake_case of the model class name (`OrderItem` → `make_order_item`).
4. **Write:** call `router.complete_code("setup_writer", messages)` with the prompt below.
5. **Run:** start a runner (`runner_factory()`) with `support_files(tp_setup)` and run
   `test_tp_smoke.py`.
6. **On failure:** if `tp_setup.py` fails to import or a smoke test fails, send the failure
   (`log_tail` + failing test messages) back to `setup_writer` with the previous source, up to
   `max_repairs` times.
7. **Save:** on success, save `tp_setup.py`, `test_tp_smoke.py` and `inputs_hash.txt`. Return
   `ok=True`. On final failure return `ok=False` with the last error, so the CLI can print it.

**Prompt** `prompts/setup_writer.md` (system part; the user part holds the facts and sources):

```
You write tp_setup.py: shared pytest fixtures and data factories for testing a FastAPI +
SQLAlchemy + SQLite application. Output ONE python code block containing the whole file.

Required contents, with these exact names:
1. An in-memory SQLite engine: create_engine("sqlite://", connect_args={"check_same_thread": False},
   poolclass=StaticPool). Create all tables from the app's ORM Base metadata at import.
2. Fixture `db_session`: yields a Session bound to that engine; after the test, roll back and
   delete all rows from every table (reverse dependency order) so tests are independent.
3. Fixture `client`: a fastapi.testclient.TestClient for the app object, with
   app.dependency_overrides[<db dependency>] returning the same db_session. Clear overrides
   after the test.
4. For EVERY ORM model listed, a plain function `make_<model_snake>(db, **overrides)` that
   builds a valid row with sensible defaults (create required parents with their own factory
   when there is a foreign key), applies overrides, adds, commits, refreshes and returns it.
   Unique fields get unique values (use a module-level counter).
5. Only if an auth dependency is given: a plain function `auth_headers(db, user=None)` that
   creates a user if needed and returns the headers the app expects (follow the app's own
   token code; do not invent a scheme).

Rules: import the app's modules by their real module paths; do not mock application code;
do not read real environment secrets; no network; keep it under 250 lines.
```

User part template: `HARNESS FACTS:` (key: value lines), `ORM MODELS SOURCE:`,
`DATABASE MODULE SOURCE:`, `AUTH DEPENDENCY SOURCE:` (or "none"), and on repairs
`PREVIOUS FILE:` + `ERROR:`.

## Task 8 — CLI `prepare` (Must)

`python -m testpulse prepare <repo_path> [--backend local|docker]`:

1. Create a run (`kind="prepare"`) and a snapshot.
2. Sync the KB and print node, edge and route counts, and how many files were reindexed vs
   skipped.
3. Build the setup files and print ok/cached/attempts/error.
4. Print the LLM calls and cost for the run.

## Task 9 — Tests (Should)

Write these, offline (FakeLLM + LocalSandbox + `tests/fixtures/mini_app`):

- `test_ledger.py`: run start/finish, LLM call logging, cache put/get.
- `test_router.py`:
  - failover to the second model on a simulated rate limit;
  - auth error raises immediately;
  - structured output repair turn;
  - cache hit on an identical call (no second FakeLLM response consumed);
  - `BudgetExceeded`.
- `test_sandbox_local.py`:
  - passing and failing test outcomes;
  - observe mode records values and flags a non-literal;
  - a timeout marks tests `timeout`;
  - the client app dir is unchanged afterwards.
- `test_setup_file.py`:
  - with a scripted valid `tp_setup.py` for mini_app, the smoke test passes and the result is
    cached on the second call;
  - with a scripted broken one followed by a valid one, the repair round is used.
- `test_sandbox_docker.py` (`@pytest.mark.docker`, skipped without Docker): start, write, run
  a passing test, stop.

---

## Acceptance checklist

- [ ] `pip install -e ".[dev]"`; `pytest` and `ruff check .` pass offline (Docker tests may be
      skipped).
- [ ] `python -m testpulse prepare fixtures/shoplite --backend local` builds the KB (the graph
      has every route in `evals/shoplite_answer_key.json`). A second run reports the files as
      unchanged and makes no embedding or LLM calls.
- [ ] The ShopLite `tp_setup.py` is accepted with the `local` backend, and with `docker` if
      Docker Desktop is running. Say in PROGRESS which backends were verified.
- [ ] Every LLM call appears in `llm_calls`, and an identical repeated call is a cache hit.
- [ ] Nothing was written under `fixtures/shoplite/` (check `git status`).

## Pitfalls

- `time_machine` must be installed in the sandbox image, or the fixed conftest fails to import.
- ShopLite reads `DATABASE_URL` and a secret key at import. The sandbox env sets
  `DATABASE_URL`; also set any required secret env var to a dummy value in the runner. Find it
  via `facts["env_vars_read"]`.
- Windows: open subprocesses with argument lists and `text=False` for stdin bytes. Normalise
  paths with `Path.as_posix()` when building in-container paths.
