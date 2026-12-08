# Contracts — names, models, config, commands, schemas

Use these exact names. Fields may be added when a milestone needs them. Renames go in
`PROGRESS.md` under "Decisions".

Sections:
1. Repo layout
2. Runtime data layout
3. Data models (`models.py`)
4. LangGraph state (`workflow/state.py`)
5. Ledger tables (`db.py`, SQLAlchemy)
6. Config (`.env`, `config.py`)
7. Sandbox interface and exact commands
8. Observe file and coverage JSON formats
9. LLM output schemas per role
10. FastAPI endpoints
11. MCP tools

## 1. Repo layout

```
pyproject.toml   .env.example   CLAUDE.md   README.md
docker/Dockerfile.sandbox
src/testpulse/
  __init__.py
  __main__.py              dev CLI (argparse): prepare | rules | plan | snapshot | change | runs | serve | mcp
  config.py                Settings + Profile + get_settings()
  models.py                Pydantic models (§3)
  db.py                    SQLAlchemy engine, ORM tables (§5), session helper
  ledger.py                small functions over db.py: start_run, log_llm_call, ...
  service.py               verify_snapshot(), verify_change(), get_findings(), get_suite()   (M5; M3 adds a first version)
  llm/
    router.py              LLMRouter (roles, failover, cache, cost, budget)
    registry.py            ModelCapabilities + CAPABILITIES dict
    fake.py                FakeLLM
    prompts.py             load_prompt(name) -> str, render(name, **fields) -> str
  prompts/                 setup_writer.md rule_reader.md writer_*.md oracle.md equiv_judge.md triage_judge.md change_reader.md
  kb/                      ported from v1 (V1_REUSE.md)
    graph/  rag/  knowledge_base.py  code_facts.py  tools.py
  sandbox/
    runner.py              SandboxRunner protocol, WarmDockerSandbox, LocalSandbox, make_runner(), SandboxPool
    results.py             ported v1 JUnit parsing + failure kinds
    coverage.py            parse_coverage_json()
  prepare/
    snapshot.py            create_snapshot(), sync_knowledge_base()              (M1)
    setup_file.py          FIXED_CONFTEST, FIXED_HELPERS, build_setup_file()       (M1)
    rulebook.py            build_rulebook(), load_rulebook()                      (M2)
  plan/
    ranker.py              rank_targets()                                          (M2)
    obligations.py         build_obligations()                                     (M2)
  generate/                                                                        (M3)
    checks.py  observe.py  writer.py  mutants.py  protect.py  suite_store.py  job.py
  hunt/                                                                            (M4)
    oracle.py  pin.py
  triage/                                                                          (M5)
    ladder.py  report.py
  change/                                                                          (M5)
    verify_change.py
  workflow/
    state.py               SnapshotState, ChangeState (§4)
    snapshot_graph.py      build_snapshot_graph()                                  (M2, grows to M5)
    change_graph.py        build_change_graph()                                    (M5)
  api/                                                                             (M5)
    app.py                 FastAPI app, routers
  mcp_server.py                                                                    (M5)
tests/                     TestPulse's own tests (offline)
  fixtures/mini_app/       tiny FastAPI+SQLite app for fast unit tests (M1)
fixtures/shoplite/         copied from v1 tests/fixtures/ecommerce_app
evals/
  shoplite_answer_key.json copied from v1 evals/ecommerce_app/answer_key.json
  score.py                 per-defect scoring (M4)
```

## 2. Runtime data layout

All under `TESTPULSE_WORKSPACE_DIR` (default `.testpulse/`). `workspace_id` =
`compute_workspace_id(repo_path)` from v1.

```
.testpulse/
  ledger.db                SQLAlchemy ledger + LLM cache
  checkpoints.db           LangGraph SqliteSaver
  qdrant/                  vector store (v1 layout)
  kb/<workspace_id>/       graph.json, ast_hashes.json, manifest.json (v1)
  setup/<workspace_id>/    tp_setup.py, test_tp_smoke.py, inputs_hash.txt
  rulebook/<workspace_id>/ cards.json   {"<section_hash>": [RuleCard, ...], ...}
  suites/<workspace_id>/   <target_slug>.py, index.json
  runs/<run_id>/
    snapshot/              copy of the client repo for this run
    work/<target_slug>/    generated files per round (debugging)
    candidates.json  findings.json  report.md  run.log
```

`run_id` = `YYYYMMDD-HHMMSS-<6 hex>`. `target_slug` = node id with `/`, `.`, `::` replaced by
`_`, for example `app_services_pricing_py__tax_cents`.

## 3. Data models (`models.py`, Pydantic v2)

```python
from typing import Any, Literal
from pydantic import BaseModel, Field

Scope = Literal["unit", "integration"]

class RuleExample(BaseModel):
    input: str                     # as written in the doc: "taxable amount 1007 cents"
    output: str                    # as written: "81 cents"

class RuleLink(BaseModel):
    node_id: str                   # graph node id, e.g. "app/services/pricing.py::tax_cents"
    confidence: float = Field(ge=0, le=1)

class RuleCard(BaseModel):
    rule_id: str                   # "R-<section_hash[:6]>-<n>", n = 1.. within the section
    quote: str                     # verbatim from the doc
    statement: str                 # plain restatement
    examples: list[RuleExample] = []
    layer: Literal["service", "api", "db"]
    links: list[RuleLink] = []
    doc_location: str              # "docs/business_rules.md > Pricing > Sales tax"
    section_hash: str

class Target(BaseModel):
    node_id: str
    scope: Scope
    score: float
    ast_hash: str
    file: str                      # repo-relative path
    start_line: int
    end_line: int
    route: str | None = None       # "POST /orders/checkout"
    rule_ids: list[str] = []       # direct links

ObligationKind = Literal["branch", "boundary", "raise", "rule"]
ObligationStatus = Literal["open", "closed", "infeasible", "waived", "finding"]

class Obligation(BaseModel):
    id: str                        # "O1".. unique within the target, in source order
    target: str
    kind: ObligationKind
    line: int | None = None        # file line of the if/compare/raise; None for rule
    side: Literal["true", "false"] | None = None       # branch only
    exception: str | None = None   # raise only: "CouponError" or "HTTPException:404"
    rule_id: str | None = None
    example_index: int | None = None                   # rule only
    detail: str                    # human text: "if qty > 99 (line 12): true side"
    status: ObligationStatus = "open"
    reason: str | None = None
    test_names: list[str] = []

class GeneratedTest(BaseModel):
    name: str                      # pytest function name (unique within target)
    target: str
    kind: Literal["protect", "bug_hunt"]
    obligations: list[str] = []
    source: str                    # source of the test function only (decorators included)
    imports: list[str] = []        # import lines this test needs
    observed: list[str] = []       # repr strings recorded in the observe-run
    pinned: bool = False           # True after pin; never edited afterwards
    expected_repr: str | None = None
    derivation: str | None = None
    from_example: bool = False
    rule_id: str | None = None

class ExecOutcome(BaseModel):      # one test in one run
    name: str
    outcome: Literal["passed", "failed", "error", "skipped"]
    failure_kind: str | None = None   # assertion | did_not_raise | exception_in_target |
                                      # exception_in_test | setup_error | collection_error | timeout
    message: str = ""
    location: str | None = None       # first project frame "app/services/pricing.py:42"

class CoverageData(BaseModel):
    lines_by_test: dict[str, list[int]]   # test name -> executed lines in the TARGET FILE
    executed_lines: list[int]             # suite-level, target file
    executed_arcs: list[tuple[int, int]]  # suite-level branch arcs, target file

class RunResult(BaseModel):
    outcomes: list[ExecOutcome]
    coverage: CoverageData | None = None
    observed: dict[str, list[str]] = {}   # test name -> repr strings (observe mode only)
    observed_errors: dict[str, str] = {}  # test name -> repr of a non-literal observed value
    duration_s: float
    exit_code: int
    log_tail: str = ""

class Mutant(BaseModel):
    id: str                        # "M1".. within target
    line: int
    col: int
    end_line: int
    end_col: int
    operator: str                  # ROR | AOR | CONST | LOGIC | RETURN | CALLDROP | LLM
    original: str                  # source segment before
    mutated: str                   # source segment after
    status: Literal["killed", "survived", "equivalent", "error"] | None = None
    killed_by: list[str] = []

class TargetResult(BaseModel):     # returned by target_worker; call TargetResult.model_rebuild() after Candidate is defined
    node_id: str
    status: Literal["done", "budget_exhausted", "error"]
    obligations: list[Obligation]
    kept_tests: list[str]          # names
    line_coverage: float           # executed / executable lines of the target function
    mutation_score: float | None   # killed / (killed + survived); None when mutation off
    candidates: list["Candidate"] = []
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str | None = None

class Candidate(BaseModel):
    id: str                        # "C-<target_slug>-<n>"
    target: str
    test: GeneratedTest            # pinned test
    rule: RuleCard
    failure: ExecOutcome
    observed_repr: str
    expected_repr: str
    oracle_samples: list[str] = [] # expected_repr of extra samples (M4 Should, M5)

Tier = Literal["confirmed", "high", "medium", "needs_decision"]

class Finding(BaseModel):
    id: str
    tier: Tier
    target: str
    file: str
    line: int | None
    rule_id: str
    rule_quote: str
    doc_location: str
    expected: str                  # repr
    observed: str                  # repr
    derivation: str
    strength: Literal["example", "consistent", "single", "split"]
    flags: list[str]
    judge_score: float | None
    judge_reason: str
    test_code: str                 # full runnable module: imports + test function
    run_command: str               # how to run it with the setup file
    log_tail: str

class ChangeVerdict(BaseModel):
    target: str
    test_name: str
    old_value: str
    new_value: str
    verdict: Literal["intended", "regression", "unclear"]
    reason: str
```

## 4. LangGraph state (`workflow/state.py`)

State values must be JSON-friendly (str, int, float, bool, list, dict, None). Store Pydantic
objects as `model.model_dump(mode="json")`. Lists filled by parallel workers use an
`operator.add` reducer.

```python
import operator
from typing import Annotated, TypedDict

class SnapshotState(TypedDict, total=False):
    run_id: str
    repo_path: str
    workspace_id: str
    snapshot_dir: str
    profile: str                         # quick | standard | thorough
    requested_targets: list[str] | None  # explicit node ids, or None = rank
    setup_dir: str                       # dir holding tp_setup.py
    rule_count: int
    targets: list[dict]                  # Target dumps
    obligations: dict[str, list[dict]]   # node_id -> Obligation dumps
    target_results: Annotated[list[dict], operator.add]   # TargetResult dumps
    findings: list[dict]                 # Finding dumps (M5)
    report_path: str
    errors: Annotated[list[str], operator.add]

class TargetTask(TypedDict):             # payload sent with Send("target_worker", ...)
    run_id: str
    repo_path: str
    workspace_id: str
    snapshot_dir: str
    profile: str
    setup_dir: str
    target: dict
    obligations: list[dict]
    budget_usd: float
    deadline_ts: float

class ChangeState(TypedDict, total=False):   # M5
    run_id: str
    repo_path: str
    workspace_id: str
    base_ref: str
    head_ref: str
    task_statement: str
    base_dir: str
    head_dir: str
    changed_nodes: list[str]
    behaviour_changes: list[dict]
    verdicts: list[dict]
    target_results: Annotated[list[dict], operator.add]
    findings: list[dict]
    report_path: str
    errors: Annotated[list[str], operator.add]
```

Graph invocation:

```python
graph = build_snapshot_graph(checkpointer)
graph.invoke(initial_state, config={"configurable": {"thread_id": run_id},
                                    "max_concurrency": settings.workers})
```

## 5. Ledger tables (`db.py`, SQLAlchemy 2.0, sync)

Engine: `create_engine(f"sqlite:///{workspace}/ledger.db")` with a `connect` event listener
that runs `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=5000`. `Base.metadata.create_all`
on first use. `session_scope()` context manager commits or rolls back. Columns are minimum;
add more if needed.

| Table | Columns |
|---|---|
| `runs` | `run_id` PK, `kind` (snapshot/change), `repo_path`, `workspace_id`, `profile`, `status` (running/done/failed), `started_at`, `finished_at`, `cost_usd`, `report_path`, `error` |
| `targets` | `id` PK, `run_id`, `node_id`, `scope`, `score`, `status`, `kept_tests`, `line_coverage`, `mutation_score`, `cost_usd`, `seconds` |
| `obligations` | `id` PK, `run_id`, `target`, `obligation_id`, `kind`, `status`, `reason` |
| `llm_calls` | `id` PK, `run_id`, `target`, `role`, `model`, `cache_key`, `cache_hit`, `in_tokens`, `out_tokens`, `cost_usd`, `latency_s`, `ok`, `error`, `created_at` |
| `llm_cache` | `cache_key` PK, `model`, `response_text`, `created_at` |
| `sandbox_runs` | `id` PK, `run_id`, `target`, `purpose` (smoke/observe/stability/coverage/mutant/pin/...), `n_tests`, `passed`, `failed`, `errors`, `seconds` |
| `mutants` | `id` PK, `run_id`, `target`, `mutant_id`, `line`, `operator`, `status` |
| `suite_tests` | `id` PK, `workspace_id`, `node_id`, `ast_hash`, `rule_hash`, `test_name`, `kind`, `file_path`, `created_run`, `active` |
| `findings` | `id` PK, `run_id`, `finding_id`, `tier`, `target`, `json` |
| `change_verdicts` | `id` PK, `run_id`, `target`, `test_name`, `verdict`, `json` |

`ledger.py` functions (minimum): `start_run(kind, repo_path, workspace_id, profile) -> run_id`,
`finish_run(run_id, status, cost_usd, report_path=None, error=None)`, `log_llm_call(...)`,
`cache_get(key) -> str | None`, `cache_put(key, model, text)`, `log_sandbox_run(...)`,
`record_target(...)`, `record_obligations(...)`, `run_cost(run_id) -> float`.

## 6. Config (`.env`, `config.py`)

```
# Keys
DEEPSEEK_API_KEY=
TESTPULSE_EMBEDDING_API_KEY=
TESTPULSE_EMBEDDING_MODEL=jina_ai/jina-embeddings-v5-omni-small

# Models per role: comma-separated litellm slugs, first = preferred, rest = failover
TESTPULSE_MODELS_SETUP_WRITER=deepseek/deepseek-v4-flash
TESTPULSE_MODELS_RULE_READER=deepseek/deepseek-v4-flash
TESTPULSE_MODELS_WRITER=deepseek/deepseek-v4-flash
TESTPULSE_MODELS_ORACLE=deepseek/deepseek-v4-flash
TESTPULSE_MODELS_EQUIV_JUDGE=deepseek/deepseek-v4-flash
TESTPULSE_MODELS_TRIAGE_JUDGE=deepseek/deepseek-v4-flash
TESTPULSE_MODELS_CHANGE_READER=deepseek/deepseek-v4-flash

TESTPULSE_LLM_TIMEOUT_SECONDS=180
TESTPULSE_LLM_MAX_RETRIES=3
TESTPULSE_LLM_CACHE=true

# Run shape
TESTPULSE_WORKSPACE_DIR=.testpulse
TESTPULSE_PROFILE=standard
TESTPULSE_MAX_TARGETS=10
TESTPULSE_WORKERS=4
TESTPULSE_RUN_BUDGET_USD=1.00
TESTPULSE_RUN_TIME_LIMIT_SECONDS=1800

# Sandbox
TESTPULSE_SANDBOX_BACKEND=docker          # docker | local
TESTPULSE_SANDBOX_IMAGE=testpulse/sandbox:latest
TESTPULSE_SANDBOX_MEMORY_LIMIT=2048m
TESTPULSE_SANDBOX_CPUS=2.0
TESTPULSE_SANDBOX_TIMEOUT_SECONDS=120

# API
TESTPULSE_API_HOST=127.0.0.1
TESTPULSE_API_PORT=8000
TESTPULSE_LOG_LEVEL=INFO
```

`config.py`:

```python
ROLES = ("setup_writer", "rule_reader", "writer", "oracle", "equiv_judge", "triage_judge", "change_reader")

@dataclass(frozen=True)
class Profile:
    name: str
    fix_setup_rounds: int
    stability_runs: int
    coverage_rounds: int
    mutation_max: int
    mutation_rounds: int
    oracle_samples_on_failure: int

PROFILES = {
    "quick":    Profile("quick",    1, 1, 1, 0,  0, 1),
    "standard": Profile("standard", 2, 2, 2, 10, 1, 3),
    "thorough": Profile("thorough", 2, 3, 3, 15, 2, 3),
}

class Settings(BaseSettings):   # env prefix handling as in v1; fields mirror .env above
    def models_for(self, role: str) -> list[str]: ...
    def profile(self, name: str | None = None) -> Profile: ...
    def effective_workers(self) -> int:  # min(TESTPULSE_WORKERS, cpu_count-1, free_ram // memory_limit), >= 1

def get_settings() -> Settings: ...   # cached
```

Model slugs above are examples; check which ones the key can use. Reasoning on/off per role is
set in `llm/registry.py` (provider-specific; check the provider's API docs when implementing).

## 7. Sandbox interface and exact commands (`sandbox/runner.py`)

```python
class SandboxRunner(Protocol):
    def start(self, snapshot_dir: Path, support_files: dict[str, str],
              extra_env: dict[str, str] | None = None) -> None: ...   # extra_env: dummy secrets the app needs at import
    def run_tests(self, files: dict[str, str], *, select: list[str] | None = None,
                  seed: int | None = None, coverage_file: str | None = None,
                  observe: bool = False, timeout_s: int | None = None) -> RunResult: ...
    def apply_mutant(self, rel_path: str, new_source: str) -> None: ...
    def restore(self, rel_path: str) -> None: ...
    def stop(self) -> None: ...
```

- `files`: test file name → source. Every call first clears the tests dir, then writes the
  three **support files** and these files. Support files (always present in `/work/tests`):
  `conftest.py` (fixed, `FIXED_CONFTEST`), `tp_helpers.py` (fixed, `FIXED_HELPERS`, defines
  `observe`), `tp_setup.py` (the accepted setup file: engine, fixtures, factories). Generated
  tests import from them: `from tp_helpers import observe` and
  `from tp_setup import make_order, ...`.
- `select`: test **names** (function names); the runner turns them into node ids
  `<file>::<name>`.
- `seed=None` → ordered run (`-p no:randomly`); an int → `-p randomly --randomly-seed=<seed>`.
- `coverage_file`: repo-relative path of the target file; when set, collect coverage and fill
  `RunResult.coverage` for that file only.
- `observe=True` → set `TESTPULSE_OBSERVE_FILE` and fill `RunResult.observed`.

**Docker layout inside the container:** `/work/app` (snapshot copy, importable),
`/work/pristine` (second copy for restoring mutants), `/work/tests` (generated tests +
`conftest.py`), `/work/out` (reports).

**Start** (one per worker, once per run):

```
docker run -d --name tp-<run_id>-w<n> --network=none --read-only
  --tmpfs /tmp:rw,size=256m --tmpfs /work:rw,exec,size=768m
  --memory=<mem> --memory-swap=<mem> --cpus=<cpus> --pids-limit=256
  --cap-drop=ALL --security-opt=no-new-privileges
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/work/app
  -e DATABASE_URL=sqlite:////tmp/app.db -e TESTPULSE_SANDBOX=1
  <image> sleep infinity
docker exec <name> mkdir -p /work/app /work/pristine /work/tests /work/out
docker exec -i <name> tar -xf - -C /work/app        # stdin = tar of snapshot_dir (see below)
docker exec <name> cp -a /work/app/. /work/pristine/
```

`docker cp` cannot write into tmpfs mounts, so the snapshot goes in as a tar stream. Build it
in Python with `tarfile.open(fileobj=BytesIO(), mode="w")` and `add(snapshot_dir, arcname=".")`,
then pass the bytes as stdin to `subprocess.run([... "tar", "-xf", "-", "-C", "/work/app"],
input=data)`.

**Write a file:** `docker exec -i <name> sh -c 'cat > /work/tests/<file>'`, with the content as
stdin bytes.

**Run tests:**

```
docker exec -w /work/tests [-e TESTPULSE_OBSERVE_FILE=/work/out/observed.jsonl] <name>
  python -m pytest <node ids or .> -q -p no:cacheprovider
  --junitxml=/work/out/junit.xml [-p no:randomly | -p randomly --randomly-seed=<seed>]
  [--cov=/work/app --cov-branch --cov-context=test --cov-report=]
```

With coverage, set `-e COVERAGE_FILE=/work/out/.coverage` on the exec, then run
`docker exec <name> python -m coverage json --data-file=/work/out/.coverage -o /work/out/cov.json --show-contexts`.
Read outputs with `docker exec <name> cat /work/out/<file>`. Remove `/work/out/*` before each
run. Kill the run with `docker exec <name> pkill -f pytest` on timeout.

**Mutants:** `apply_mutant` writes the new source to `/work/app/<rel_path>`; `restore` runs
`cp /work/pristine/<rel_path> /work/app/<rel_path>`.

**Stop:** `docker rm -f <name>`.

**`LocalSandbox`:** the same layout in a temp dir, using the host interpreter
(`sys.executable`), with a minimal environment (v1 `LocalSubprocessRunner` rules: no TestPulse
secrets) and the same env vars, `DATABASE_URL` pointing into the temp dir. pytest-cov,
coverage, pytest-randomly and time-machine are dev dependencies of TestPulse so the local
backend can run them.

**`SandboxPool`:** created per run with `effective_workers()` runners started lazily.
`acquire()` / `release()` use a `queue.Queue`. `close()` stops all runners. One pool per run,
held in a module-level dict keyed by `run_id` (graph state must stay JSON-friendly).

`make_runner(backend)` returns `WarmDockerSandbox` or `LocalSandbox`. If the docker backend is
unavailable, raise `SandboxUnavailableError` with the build command. Never fall back.

## 8. Observe file and coverage JSON

**Observe file** (`observed.jsonl`): one JSON object per `observe()` call, in call order:

```json
{"test": "test_tax_rounds_half_up", "index": 0, "repr": "80", "ok": true}
{"test": "test_order_object", "index": 0, "repr": "<Order ...>", "ok": false}
```

`test` is the function name parsed from the env var `PYTEST_CURRENT_TEST`. `ok` is true when
`ast.literal_eval(repr(value)) == value` and the type is allowed. `tp_helpers.py` contains the exact helper (M1 gives the code).

**Coverage JSON** (`coverage json --show-contexts`): under `files`, each measured file has
`executed_lines`, `missing_lines`, `executed_branches` (list of `[from, to]`),
`missing_branches`, and `contexts` (`{"<line>": ["<context>", ...]}`). File keys may be
absolute (`/work/app/app/services/pricing.py`) or relative; normalise by stripping everything
up to and including `/work/app/` (or the local temp app dir) and using forward slashes.
Context strings look like `test_tax.py::test_tax_normal|run`; take the part after `::` and
before `|` as the test name. An empty context `""` is code that ran outside any test, such as
module import; ignore it for per-test data.

`parse_coverage_json(path, target_file) -> CoverageData` fills `lines_by_test` from contexts,
and `executed_lines` / `executed_arcs` from the suite-level fields.

## 9. LLM output schemas per role

Every structured output is JSON validated with Pydantic. The router's
`complete_structured(role, messages, schema)` handles fences, parsing, one repair turn and
failover. Code outputs use `complete_code(role, messages)`, which returns the largest fenced
```python block.

```python
class SetupWriterOut:      # code output, not JSON: one ```python block = the whole tp_setup.py

class RuleReaderOut(BaseModel):
    rules: list[RuleCardDraft]
class RuleCardDraft(BaseModel):
    quote: str
    statement: str
    examples: list[RuleExample] = []
    layer: Literal["service", "api", "db"]
    links: list[RuleLink] = []          # node_ids only from the candidates shown

class WriterOut:          # code output: one ```python test module

class OracleOut(BaseModel):
    applicable: bool
    expected: Any = None               # JSON value: number, string, bool, null, list, object
    derivation: str
    from_example: bool = False
    reason_if_not_applicable: str | None = None

class EquivJudgeOut(BaseModel):
    equivalent: bool
    reason: str

class TriageJudgeOut(BaseModel):
    score: float = Field(ge=-1, le=1)  # 1 = certainly a real app bug, -1 = certainly a test/oracle error
    reason: str

class ChangeReaderOut(BaseModel):
    verdicts: list[ChangeVerdictDraft]
class ChangeVerdictDraft(BaseModel):
    test_name: str
    verdict: Literal["intended", "regression", "unclear"]
    reason: str
```

## 10. FastAPI endpoints (`api/app.py`, M5)

| Method | Path | Body / result |
|---|---|---|
| GET | `/health` | `{"status": "ok"}` |
| POST | `/runs/snapshot` | body `{repo_path, targets?, profile?}` → `{run_id}`; the run starts as a background task |
| POST | `/runs/change` | body `{repo_path, base_ref, head_ref, task_statement}` → `{run_id}` |
| GET | `/runs` | last 50 runs from the ledger |
| GET | `/runs/{run_id}` | run row + per-target rows |
| GET | `/runs/{run_id}/findings` | `list[Finding]` |
| GET | `/runs/{run_id}/report` | `report.md` as `text/markdown` |
| GET | `/suites/{workspace_id}` | saved tests per target (from `suite_tests`) |

## 11. MCP tools (`mcp_server.py`, M5)

| Tool | Input | Output |
|---|---|---|
| `verify_snapshot` | `repo_path`, `targets?: list[str]`, `profile?` | `{run_id, findings, targets: [{node_id, obligations_closed, obligations_open, tests_kept, line_coverage, mutation_score}], cost_usd, seconds, report_path}` |
| `verify_change` | `repo_path`, `base_ref`, `head_ref` (`"WORKTREE"` = uncommitted working tree), `task_statement` | `{run_id, verdicts, findings, suite_updates, cost_usd, seconds, report_path}` |
| `get_findings` | `run_id` | `list[Finding]` |
| `get_suite` | `repo_path`, `target?` | saved tests with hashes |
