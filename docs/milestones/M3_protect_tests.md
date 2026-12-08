# M3 — Protect tests

**Goal:** for each planned target, generate a small, strong, stable set of protect tests, save
it, and run all targets in parallel through LangGraph. At the end,
`python -m testpulse snapshot fixtures/shoplite --targets ...` prints a per-target table:
obligations closed and open, tests kept, line coverage, mutation score, cost and time.

This is the biggest milestone. Do the Must tasks in order. Each one builds on the one before.

**Read:** ARCHITECTURE §2 (observe), §4 (closure rules), §5, §6, §9, §11 · CONTRACTS §3
(`GeneratedTest`, `ExecOutcome`, `CoverageData`, `RunResult`, `Mutant`, `TargetResult`), §4,
§7, §8.

**Not in this milestone:** `rule` obligations (they stay `open`; M4 handles them), findings,
FastAPI, MCP.

---

## Task 1 — Sandbox: coverage, select, mutants (Must)

Finish the parts of CONTRACTS §7 that M1 stubbed, in both `WarmDockerSandbox` and
`LocalSandbox`:

- `coverage_file`: add `--cov=<app dir> --cov-branch --cov-context=test --cov-report=` and
  `COVERAGE_FILE`, then run `coverage json --show-contexts` and parse the result with
  `sandbox/coverage.py::parse_coverage_json(path, target_file) -> CoverageData` (CONTRACTS §8).
- `select`: pass node ids `<file>::<name>`.
- `apply_mutant` / `restore`.

Unit-test `parse_coverage_json` on a small saved JSON sample (generate one with the local
backend on mini_app and commit it as a test fixture).

## Task 2 — The job object (Must)

`generate/job.py`:

```python
@dataclass
class TargetJob:
    target: Target
    obligations: dict[str, Obligation]          # id -> obligation
    cards: list[RuleCard]                       # direct cards for this target
    profile: Profile
    settings: Settings
    router: LLMRouter
    runner: SandboxRunner
    kb: KnowledgeBase
    snapshot_dir: Path
    work_dir: Path                              # runs/<run_id>/work/<target_slug>/
    file_source: str                            # target file source (from snapshot)
    tests: dict[str, GeneratedTest] = field(default_factory=dict)   # every test ever accepted into processing
    kept: list[str] = field(default_factory=list)                   # names of currently kept tests
    coverage: CoverageData | None = None        # from the last coverage run of the kept suite
    mutants: list[Mutant] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)                  # human-readable log lines
    deadline_ts: float = 0.0

    def check_deadline(self) -> None   # raise BudgetExceeded("time") when time.time() > deadline_ts
```

Helpers in the same file:

- `executable_lines(file_source, start, end) -> set[int]`: the `lineno` of every `ast.stmt`
  inside the target function, excluding the `def` line, docstring statements and nested
  function bodies.
- `target_slug(node_id) -> str` (CONTRACTS §2).

## Task 3 — Test module parsing and assembly (Must)

`generate/writer.py` (parsing part):

```python
def parse_module(source: str, target: str, kind: str = "protect") -> tuple[list[str], list[GeneratedTest]]
    # imports: source text of top-level Import / ImportFrom statements (ast.get_source_segment)
    # tests: each top-level FunctionDef named test_*; GeneratedTest.source = the function's full
    #        source including decorators (use node.decorator_list[0].lineno if decorators exist);
    #        obligations = string args of a @pytest.mark.obligations(...) decorator.
    # Top-level helper functions or constants defined by the Writer: append their source to
    # every test's imports list as a "preamble" entry (rare; keep simple).
def assemble_module(tests: list[GeneratedTest]) -> str
    # ordered, de-duplicated union of imports; always "import pytest" first; then
    # "from tp_helpers import observe" if any test source contains "observe("; then the test
    # sources separated by two blank lines.
def unique_name(name: str, existing: set[str]) -> str   # name, name_2, name_3 ...
```

When a new test's name already exists in `job.tests`, rename it with `unique_name` (replace
`def <old>(` once in its source).

## Task 4 — Check 0 (Must)

`generate/checks.py`:

```python
def check_test(test: GeneratedTest, target: Target, in_repo_modules: set[str]) -> str | None
    """None if ok, else a one-line reason shown to the Writer."""
```

Parse `test.source` with `ast`. Reject, with the reason in brackets, when:

1. No check at all: no `assert`, no `observe(...)` call, and no `pytest.raises` →
   `"no assertion, observe() or pytest.raises"`.
2. Always-true assertion: `assert <Constant>`, `assert x == x` (identical `ast.dump` of both
   sides), or every check in the test is `is not None`, `!= None` or `isinstance(...)` →
   `"assertion cannot fail"`.
3. An `assert` or `observe(...)` nested inside `If`, `For`, `While` or `Try` →
   `"conditional assertion"`. `observe(...)` must be a direct statement of the function body
   (`ast.Expr` in `body`) → otherwise `"observe() must be a top-level statement"`.
   `observe` must have exactly one positional argument.
4. `try:` with an `except` whose body is only `pass` or `...` → `"swallowed exception"`.
5. Target not exercised:
   - **unit scope:** no `Call` whose function is `Name(id=<target label>)` or
     `Attribute(attr=<target label>)` → `"target <label> is never called"`;
   - **integration scope:** no call `client.<method>(...)` where `<method>` is the route's HTTP
     method in lower case and the first argument is a string or f-string containing the route's
     first static path segment → `"route <METHOD path> is never requested"`.
6. Mocking in-repo code: a call to `patch`, `patch.object`, `mock.patch`, `mocker.patch` or
   `monkeypatch.setattr` whose first argument is a string starting with a module in
   `in_repo_modules`, or a `Name` imported from one → `"mocks application code"`.
   `in_repo_modules` = the top-level module names of the snapshot's Python packages.
7. Forbidden calls: `time.sleep`, `requests.*`, `httpx.get/post/Client` (the `client`
   fixture is fine), `socket.*`, `random.*` without a `random.seed(...)` in the same test →
   `"non-deterministic or network call: <name>"`.

Unit-test every rule with a positive and a negative example.

## Task 5 — Observe rewrite (Must)

`generate/observe.py`:

```python
def observe_calls(source: str) -> list[ast.Expr]
    # top-level Expr(Call(Name("observe"))) statements of the test function, in order
def rewrite_observes(test: GeneratedTest, values: list[str]) -> str
    # len(values) must equal len(observe_calls); else raise ValueError
    # for each call, replace its full line span with:
    #   <indent>assert <arg_src> == <value>
    # where arg_src = ast.get_source_segment(source, call.args[0]); if arg_src contains a
    # newline, wrap it: assert (\n<arg_src>\n) == <value>
    # values are the repr strings recorded in the observe-run, inserted verbatim
    # comments elsewhere in the function are preserved (edit lines, do not ast.unparse)
def mask_observe(test: GeneratedTest) -> str       # M4: observe(<VALUE TO PREDICT>)
```

Reject a recorded value longer than 1,500 characters with the feedback "observed value too
large; observe a smaller field".

Example (both must hold in a unit test):

```python
# before                                        # after, values ["800", "[1, 2]"]
def test_x(db_session):                          def test_x(db_session):
    order = make_order(db_session)                   order = make_order(db_session)
    observe(tax_cents(10_000))                       assert tax_cents(10_000) == 800
    # keep this comment                              # keep this comment
    observe(sorted(ids(order)))                      assert sorted(ids(order)) == [1, 2]
```

## Task 6 — Writer prompts and calls (Must)

`generate/writer.py` (prompt part):

```python
def build_context(job: TargetJob) -> str
def write_tests(job: TargetJob, mode: str, task_text: str) -> list[GeneratedTest]
    # mode in {"draft", "coverage", "mutant", "fix"}; M4 adds "twin"
    # system = render("writer_system") ; user = build_context(job) + "\n\n" + render(f"writer_{mode}", ...) + task_text
    # router.complete_code("writer", messages, tools=toolbox schemas, tool_handler=toolbox.call)
    # -> parse_module(...) -> rename duplicates -> return tests (not yet checked)
```

`build_context` must produce these blocks **in this order**, each starting with a header line:

1. `## Setup helpers`: for each top-level function in `tp_setup.py`, its signature line, and
   for fixtures, `fixture <name>`. Note that factories are imported with
   `from tp_setup import ...` and fixtures are used as test arguments.
2. `## Rules for this module`: the direct cards' `rule_id: statement` (empty in M3 if none).
3. `## Target`: node id, scope, route, file path, import line
   (`from <module_path> import <label>`), and the target source with file line numbers
   (`  42| code`).
4. `## Functions it calls`: for each direct callee (`behavioural_successors`), its signature +
   docstring; the full source if ≤ 40 lines.
5. `## How callers use it`: for each direct caller, only the source lines that call the target,
   with ±1 line of context and line numbers. Max 5 callers.
6. `## Constants and classes`: v1 `code_facts.collect_module_constants` and
   `collect_type_context` (ORM models included for integration targets).

Cap the whole context at about 14,000 characters by trimming blocks 4–6 first.

**Prompt** `prompts/writer_system.md`:

```
You write pytest tests for one target function or API route of a Python FastAPI + SQLAlchemy
application. Output ONE python code block containing a complete test module.

Hard rules:
- Never type an expected value. Where you would write `assert x == <value>`, write `observe(x)`.
  TestPulse records the real value and turns it into an assertion. observe() takes ONE argument,
  must be a plain statement in the test body (never inside if/for/while/with/try), and must
  receive a primitive: number, string, bool, None, or a list/dict of those (for example
  resp.status_code, resp.json(), order.total_cents) - never an ORM object or response object.
- For expected errors use `with pytest.raises(ExceptionType):` around the call, without observe().
  For HTTP errors in route tests, observe(resp.status_code) and observe(resp.json()).
- Import `observe` with `from tp_helpers import observe`. Import factories from tp_setup
  (for example `from tp_setup import make_order`). Use fixtures by name as test arguments:
  `db_session` for unit tests, `client` (and `db_session` to create data) for route tests.
- Unit tests call the target directly with real objects from factories and a real db_session.
  Route tests send requests with `client`. Never mock or patch the target or any module of the
  application. Do not use the network, sleep, or unseeded randomness.
- Tag every test with the checklist items it covers: `@pytest.mark.obligations("O3", "O7")`.
- Name tests `test_<what_it_checks>`; one behaviour per test; keep each test short.
- Use the tools only if something you need is missing from the context.
```

Mode prompts (`writer_draft.md`, `writer_coverage.md`, `writer_mutant.md`, `writer_fix.md`) are
short task blocks. `task_text` is filled in by code:

- **draft:** "Write tests that cover these checklist items. For a boundary item, test the
  values exactly on both sides of the boundary. For a raise item, trigger it. Items:" + one line
  per obligation (`O3 boundary: qty > 99 (line 12)`).
- **coverage:** "These lines of the target never ran in any test. Write new tests that make
  them run. Do not rewrite existing tests. Lines:" + `  57| <source line>` lines + open
  branch obligations.
- **mutant:** "Each change below to the target code is NOT detected by any current test. Write
  a test that passes on the original code and would fail if the change were made." + for each:
  `line N: <original segment>  →  <mutated segment>`.
- **fix:** "These tests failed to run. Fix only the setup and calls so they run; keep the same
  intent and the same observe() calls. Return the fixed tests only." + for each: the test
  source and the error message (failure kind + first 25 lines).

## Task 7 — The processing pipeline for new tests (Must)

`generate/protect.py`:

```python
def process_new_tests(job: TargetJob, tests: list[GeneratedTest], purpose: str) -> list[str]
    """Check 0 -> observe-run -> fix-setup loop -> rewrite -> stability runs.
    Adds survivors to job.tests and job.kept; returns their names."""
```

Steps:

1. **Check 0:** run `check_test` on each test. Collect the rejects with their reasons and send
   them once to `write_tests(mode="fix")` with the reasons as errors. Re-check the returned
   tests. Drop anything still failing. Log each drop to `job.notes`.
2. **Observe-run:** `runner.run_tests({"test_new.py": assemble_module(tests)}, observe=True,
   purpose=f"observe:{purpose}")`.
3. **Classify each test:**
   - passed, and every observe value is `ok` → ready;
   - `setup_error`, `collection_error`, `exception_in_test`, or any non-literal observe value
     → **fix list**;
   - `exception_in_target` → fix list, with the hint "the target raised <exc>; if this is
     expected behaviour, use pytest.raises; otherwise use valid inputs". If it is still raised
     after the fix rounds, drop the test and add a note
     `"target raised <exc> with inputs from <test>"`. M5 may report these as crashes.
4. **Fix-setup loop:** up to `profile.fix_setup_rounds`. Send the fix list to
   `write_tests(mode="fix")`, replace those tests (match by name), then go back to steps 2–3
   for them only. Drop what is still broken.
5. **Rewrite** the ready tests with `rewrite_observes` (values ordered by `index`).
6. **Stability:** run the module containing the **kept tests plus the newly rewritten tests**
   `profile.stability_runs` times, with seeds `[11, 22, 33][:n]`. A new test that is not
   `passed` in every run → dropped as flaky. If a previously kept test fails in these runs,
   drop the whole new batch and note "new tests broke test isolation".
7. Add the survivors to `job.tests` and `job.kept`. Return their names.

## Task 8 — Coverage, closure and the coverage loop (Must)

```python
def measure(job: TargetJob) -> None
    # run all kept tests once, ordered, with coverage_file=target.file; set job.coverage
def close_obligations(job: TargetJob) -> None
def coverage_loop(job: TargetJob) -> None
```

**Closure rules** (`close_obligations`, using `job.coverage` of kept tests):

- **`branch`, true side:** the line of the first statement of the `If`/`While` body is in
  `executed_lines`.
- **`branch`, false side:**
  - `orelse` is non-empty: the line of its first statement is in `executed_lines`;
  - otherwise: any arc `(if_line, x)` in `executed_arcs` with `x` ≠ the body's first line.

  Find the node again with `ast` by line number.
- **`raise`:** some kept test tagged with this obligation id has the raise line in its
  `lines_by_test` entry, and its source contains `pytest.raises(<ExceptionName>` (or, for
  `HTTPException:N`, `== N` in a `status_code` assertion).
- **`boundary`:** closed by Task 9 (its ROR mutant is killed).

Set `status="closed"` and append the closing test names to `test_names`.

**`coverage_loop`:** up to `profile.coverage_rounds` times:

1. Compute `missing = executable_lines - executed_lines` (target function only) and the open
   branch obligations.
2. Stop if both are empty.
3. Call `write_tests(mode="coverage")` with the missing lines (each with its source text) and
   the open branch items.
4. Run `process_new_tests`, then `measure` and `close_obligations`.
5. Stop early if the round added no new executed line.

## Task 9 — Mutants and the mutant loop (Must)

`generate/mutants.py`:

```python
def generate_mutants(file_source: str, target: Target, covered_lines: set[int],
                     boundary_lines: set[int], max_n: int) -> list[Mutant]
def mutated_file(file_source: str, m: Mutant) -> str        # replace the node's exact span
def mutated_function(file_source: str, target: Target, m: Mutant) -> str   # for the judge
def run_mutants(job: TargetJob, mutants: list[Mutant], only_tests: list[str] | None = None) -> None
def mutant_loop(job: TargetJob) -> None
```

- **Generation:**
  - Walk the target function's AST. For each node on a covered line, emit the operators from
    ARCHITECTURE §9.
  - Each mutant stores `line`, `col`, `end_line`, `end_col` (add these fields to `Mutant`),
    `original = ast.get_source_segment(...)` and `mutated = ast.unparse(mutated_node)`.
  - **Order:** first the ROR mutant of every comparison on a `boundary` obligation line (always
    included, even when `max_n == 0`); then the others sorted by line. Cap the total at
    `max(max_n, number of boundary mutants)`.
  - Ids are `M1..`, in that order.
- **`run_mutants`:** for each mutant:
  1. Find the covering tests: kept tests whose `lines_by_test` contains `m.line` (intersected
     with `only_tests` if given). If there are none, set `status=None` and note "not covered".
  2. `runner.apply_mutant(target.file, mutated_file(...))`.
  3. Run those tests (`select`), ordered, with a 60 s timeout.
  4. `runner.restore(target.file)`.
  5. If any test failed, errored or timed out: `killed`, with `killed_by` = those tests.
     Otherwise: `survived`.

  Log each mutant to the `mutants` table.
- **Equivalence:** for each survivor, call `complete_structured("equiv_judge", ...,
  EquivJudgeOut)` with the original and mutated function source. `equivalent=True` → status
  `equivalent`. Prompt `prompts/equiv_judge.md`: "Two versions of a Python function differ in
  one place. Decide whether they behave identically for every possible input and state
  (including exceptions and side effects). Answer JSON {"equivalent": bool, "reason": str}.
  When unsure, answer false."
- **`mutant_loop`:**
  1. Run all generated mutants once.
  2. Close each `boundary` obligation whose ROR mutant is killed.
  3. Then, up to `profile.mutation_rounds` times:
     - take up to 5 real survivors;
     - call `write_tests(mode="mutant")`;
     - run `process_new_tests`;
     - re-run those survivors against the new tests only;
     - `measure`;
     - stop early if the round killed nothing new.
- **Score:** `killed / (killed + survived)`, ignoring equivalent and uncovered mutants. `None`
  when no mutant ran.

## Task 10 — Contribution filter and suite store (Must)

```python
def contribution_filter(job: TargetJob) -> None
```

1. Run `measure` once more.
2. For each kept test, build its features:
   - `("L", line)` for every target-function line in its `lines_by_test`;
   - `("K", mutant_id)` for every mutant it killed;
   - `("O", obligation_id)` for every obligation whose `test_names` include it.
3. Sort the tests by number of features (descending), then by name.
4. Walk the list. Keep a test if it has at least one feature not yet covered by the kept set,
   and add its features to the covered set.
5. Pinned bug-hunting tests (M4) are always kept.
6. Set `job.kept` to the result and note how many tests were removed.

`generate/suite_store.py`:

```python
def save_suite(job: TargetJob, workspace_id: str, run_id: str) -> Path
def load_suite(workspace_id: str, node_id: str) -> tuple[str, dict] | None   # (module source, index entry)
def rule_hash(cards: list[RuleCard]) -> str   # sha256 of sorted "rule_id:statement" lines
```

- **`save_suite`:**
  - writes `suites/<workspace_id>/<slug>.py` = `assemble_module(kept tests)`;
  - updates `suites/<workspace_id>/index.json`:
    `{slug: {node_id, ast_hash, rule_hash, tests: [names], kinds: {name: kind}, run_id}}`;
  - in `suite_tests`, sets `active=False` on the old rows for this node and inserts the new
    rows.

## Task 11 — Target worker and graph fan-out (Must)

```python
def protect_target(job: TargetJob) -> None
    # draft (structural obligations) -> process_new_tests -> measure -> close_obligations
    # -> coverage_loop -> mutant_loop (boundary mutants always; loop only if profile allows)
    # -> contribution_filter ; call job.check_deadline() between steps
```

In `workflow/snapshot_graph.py`:

- `target_worker(task: TargetTask) -> dict`:
  1. Build the settings, an `LLMRouter(run_id, target, budget=Budget(task["budget_usd"]))`,
     the KB, the cards and the profile.
  2. `get_pool(run_id, ...)`, then `acquire()` a runner.
  3. Build the `TargetJob` and run `protect_target`.
  4. `save_suite`.
  5. Build a `TargetResult`.
  6. In `finally`, `release()` the runner.

  Errors:
  - `BudgetExceeded` → status `budget_exhausted` (still filter and save what was kept);
  - any other exception → status `error`, with the message and a traceback tail in `error`.

  Never let one target crash the graph. Record the target row in the ledger. Return
  `{"target_results": [result.model_dump(mode="json")]}`.
- **Fan-out:** replace `plan → END` with a conditional edge `fan_out(state) -> list[Send]`.
  It sends one `Send("target_worker", TargetTask)` per target, with
  `budget_usd = (run budget − cost so far) / n_targets` and
  `deadline_ts = run start + TESTPULSE_RUN_TIME_LIMIT_SECONDS`.
- **Collect:** `target_worker → collect → END`. The `collect` node calls `close_pool(run_id)`,
  sums the costs, calls `finish_run`, and writes a simple `report.md` (the per-target table).
  M5 replaces it with triage and the full report.
- **Invoke** with `config={"configurable": {"thread_id": run_id}, "max_concurrency":
  settings.effective_workers()}`.

`service.py`: `verify_snapshot(repo_path, targets=None, profile=None) -> dict` runs the graph
and returns `{run_id, targets: [...summary...], cost_usd, seconds, report_path}`.

CLI: `python -m testpulse snapshot <repo_path> [--targets a,b] [--profile standard]
[--backend local|docker]` prints the per-target table:
`target | scope | obligations closed/open | tests kept | line cov | mutation | cost | s`.

## Task 12 — Tests (Should)

Offline, on mini_app (FakeLLM + LocalSandbox):

- `test_observe.py`: the rewrite example from Task 5; a multi-line argument; mismatched value
  count raises; comments preserved.
- `test_checks.py`: every Check 0 rule, positive and negative.
- `test_protect_pipeline.py`, with scripted Writer outputs:
  - a draft with one good test and one with a fixture typo;
  - the fix round repairs the typo;
  - a flaky test (reads a module-level counter) is dropped;
  - the contribution filter drops an exact duplicate.
- `test_mutants.py`:
  - generation order (boundary first);
  - `mutated_file` changes only the node's span;
  - the kill matrix with a test that catches `>`→`>=` and one that doesn't.
- `test_graph_fanout.py`: two targets on mini_app through the full graph with
  `max_concurrency=2`; both `TargetResult`s are present; the pool is closed.

## Task 13 — Realistic fault mutants (Stretch)

Ask the Writer (a small JSON prompt) for up to 3 single-line "plausible developer mistakes"
based on the target's rule cards. Validate that each parses and changes exactly one line of
the target, then add them as `operator="LLM"` mutants.

---

## Acceptance checklist

- [ ] `pytest` and `ruff check .` pass offline.
- [ ] Live on ShopLite, `standard` profile, with the targets listed in the answer key's
      `writer_eval_targets` (or the bug sites if that key is missing), using docker if
      available, else local:
  - every target finishes with status `done` or `budget_exhausted`, not `error`;
  - every kept test passes when the saved suite file is re-run on its own, twice.
- [ ] Each target reports branch obligations closed or open with a reason, line coverage and a
      mutation score. Totals (LLM calls, cost, wall time) are recorded in PROGRESS.
- [ ] Wall time is roughly ≤ 120 s per target with 4 workers. If it is far off, record where
      the time went (from `llm_calls` and `sandbox_runs`) rather than tuning endlessly.
- [ ] `git status` shows nothing changed under `fixtures/shoplite/`.

## Pitfalls

- Protect tests on buggy code lock in the bug (for example, N1's tax of 80). That is expected
  and correct for protect tests.
- If the same setup error repeats across targets, fix `tp_setup.py` generation (M1 prompt) or
  the Writer system prompt, not the loops.
- Keep `observe()` values primitive. The most common Writer mistake will be `observe(order)`.
  The feedback text must say what to observe instead.
- Coverage context names include the file name. Map them by test function name and make sure
  test names are unique within the module (`unique_name`).
