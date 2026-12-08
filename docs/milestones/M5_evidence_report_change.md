# M5 — Evidence ladder, report, FastAPI, MCP, verify_change

**Goal:**
- turn candidates into tiered **Findings**;
- write the final report;
- expose TestPulse over **FastAPI** and **MCP**;
- add the regression entry point **`verify_change`** as a second LangGraph workflow.

At the end, a coding agent can call `verify_snapshot` and `verify_change` over MCP and get
tiered findings back.

**Read:** ARCHITECTURE §1, §8, §10 (`triage_judge`, `change_reader`), §12, §13 · CONTRACTS §3
(`Finding`, `ChangeVerdict`), §4 (`ChangeState`), §5, §9, §10, §11.

**Not in this milestone:** patch probe, extra-evidence rounds, async SQLAlchemy apps, a web
dashboard UI.

---

## Task 1 — Evidence ladder (Must)

`triage/ladder.py`:

```python
@dataclass
class LadderResult:
    finding: Finding | None          # None when dropped as Problem A
    dropped_reason: str | None

def structure_ok(c: Candidate) -> tuple[bool, str]
def answer_strength(c: Candidate) -> str          # example | consistent | single | split
def localise(c: Candidate, kb, snapshot_dir: Path) -> dict   # {file, line, source_line, constants}
def flags_for(c: Candidate, all_candidates: list[Candidate], cards: list[RuleCard], target: Target) -> list[str]
def judge(router, c: Candidate, loc: dict) -> TriageJudgeOut
def assign_tier(strength: str, flags: list[str], score: float) -> Tier | None    # None = drop
def run_ladder(c: Candidate, ctx) -> LadderResult
```

**Rules:**

1. **`structure_ok`:**
   - `c.failure.failure_kind == "assertion"`;
   - the failure's `location` points into the test file;
   - the pinned test source contains `assert <expr> == <expected_repr>` exactly once.

   If not → drop with reason "structure".
2. **`answer_strength`:**
   - `example` if `c.test.from_example`;
   - else, with no extra samples → `single`;
   - else, all samples equal to `expected_repr` → `consistent`;
   - otherwise → `split`.
3. **`localise`:**
   - take the deepest frame in an app file (not a test, not site-packages) from
     `c.failure.message`, using v1 `results.py` helpers;
   - if there is none, use the target's `return` statement line;
   - attach that source line and the UPPER_CASE names it reads, with their values from
     `code_facts.module_globals`.
4. **`flags_for`:**
   - **False-alarm flags:**
     - `float_value` (the observed repr contains `.` or `e` and parses as a float);
     - `time_or_id_like` (the expected or observed value matches an ISO datetime pattern, or
       is a 32+ hex string);
     - `layer_mismatch` (`rule.layer == "api"` and target scope `unit`, or `rule.layer ==
       "service"` and target scope `integration`, unless the route calls the linked function
       directly);
     - `weak_link` (the rule→target link confidence is < 0.6);
     - `conflicting_rule` (another card linked to the same target, whose examples have the
       same input text but a different output).
   - **Real-bug flags:**
     - `repeated` (another candidate on the same `rule_id` fails in the same run);
     - `example_mismatch` (strength `example`).
5. **`judge`:**
   - `complete_structured("triage_judge", ..., TriageJudgeOut)`;
   - the prompt builder takes only `(c.test.source, c.failure.message[:3000], rule quote,
     statement, examples, loc, c.test.derivation, observed, expected)`;
   - never the Writer conversation or other targets.

   Prompt `prompts/triage_judge.md`:

   ```
   A test was written to check a documented business rule. Its expected value was computed from
   the documentation by someone who could not see the code; the code produced a different value.
   Decide how likely it is that the APPLICATION is wrong (a real bug) rather than the test or the
   expected value (wrong reading of the rule, rule not applicable here, wrong layer, rounding or
   formatting detail, unrealistic setup).
   Score from -1 (certainly the test/expectation is wrong) to 1 (certainly a real application bug).
   Give a short reason that cites the rule text and the code line shown.
   Answer JSON only: {"score": float, "reason": str}
   ```
6. **`assign_tier`:** implement the table in ARCHITECTURE §8 exactly. "False-alarm flag" means
   any of the five false-alarm flags. Unit-test every row.

## Task 2 — Report (Must)

`triage/report.py`:

```python
def build_findings(run_id: str, candidates: list[Candidate], ctx) -> list[Finding]
def write_report(run_id: str, state: dict, findings: list[Finding]) -> Path
```

`Finding.test_code` = `assemble_module([pinned test])`. `run_command` = the command to run it
from a copy of the setup dir (shown once in the report header: "copy tp_setup.py,
tp_helpers.py and conftest.py next to the test file, put the app on PYTHONPATH, run pytest").

`report.md` sections, in order:
1. Header: run id, repo, profile, date, total cost, wall time.
2. **Findings**, grouped by tier (`confirmed`, `high`, `medium`, `needs_decision`). Each
   finding shows:
   - title: `<target> breaks <rule_id>`;
   - the quote and doc location;
   - expected vs observed;
   - the derivation;
   - the localisation line;
   - flags and the judge's score and reason;
   - the test code block.
3. **Targets** table: target, scope, obligations (closed / open / infeasible / waived /
   finding), tests kept, line coverage, mutation score, cost, seconds, status.
4. **Open obligations**, per target, each with its reason.
5. **Notes**: crash notes from M3 and dropped Problem A candidates (one line each).

Also save `findings.json` and insert the rows into the `findings` table.

## Task 3 — Graph: triage and report nodes (Must)

In `workflow/snapshot_graph.py`, replace `collect` with:
- `triage`: gathers the candidates from `target_results`, runs the ladder on each (in a
  thread pool of 4), and sets `findings`;
- `report`: writes the report, `finish_run`, `close_pool`.

The edges become `target_worker → triage → report → END`.

## Task 4 — Service, FastAPI and MCP (Must)

`service.py` (the one place both interfaces call):

```python
def verify_snapshot(repo_path: str, targets: list[str] | None = None, profile: str | None = None) -> dict
def verify_change(repo_path: str, base_ref: str, head_ref: str, task_statement: str, profile: str | None = None) -> dict
def get_findings(run_id: str) -> list[dict]
def get_suite(repo_path: str, target: str | None = None) -> list[dict]
def list_runs(limit: int = 50) -> list[dict]
def get_run(run_id: str) -> dict
```

Return shapes are in CONTRACTS §11. The `targets` summary per target is
`{node_id, scope, status, obligations_closed, obligations_open, tests_kept, line_coverage,
mutation_score, findings}`.

**FastAPI** (`api/app.py`): the endpoints in CONTRACTS §10.
- `POST /runs/...` starts the service function in a `BackgroundTasks` thread and returns the
  `run_id` at once. Generate the `run_id` first and pass it into the service function (add an
  optional `run_id` parameter).
- Errors are returned as JSON with HTTP 4xx/5xx.
- CLI `python -m testpulse serve` runs uvicorn on `TESTPULSE_API_HOST` / `PORT`.
- Write a few `TestClient` tests with the service functions monkeypatched.

**MCP** (`mcp_server.py`):
- use `from mcp.server.fastmcp import FastMCP`; `mcp = FastMCP("testpulse")`;
- define the four tools from CONTRACTS §11 with type-hinted parameters and docstrings (the
  docstrings are what the coding agent reads, so say plainly what each tool does and how long
  it may take);
- `python -m testpulse mcp` runs `mcp.run()` over stdio;
- logging must go to stderr, never stdout (stdout carries the MCP protocol).

Add to `README.md` how to register the server with Claude Code
(`claude mcp add testpulse -- <path to .venv python> -m testpulse mcp`) and the equivalent JSON
config for other clients.

## Task 5 — `verify_change` workflow (Must)

`change/verify_change.py` holds plain functions; `workflow/change_graph.py` wires them with
`ChangeState` (CONTRACTS §4).

Nodes:

1. **`prepare_change`:**
   - `start_run(kind="change")`;
   - export base into `runs/<id>/base/` with
     `git -C <repo> archive --format=tar <base_ref>`, extracted with Python `tarfile`;
   - head: if `head_ref == "WORKTREE"`, `create_snapshot(repo)` into `runs/<id>/head/`;
     otherwise export it like base;
   - `sync_knowledge_base` for both (they get different workspace ids; use
     `compute_workspace_id` on the export dirs, but store suites under the **repo's**
     workspace id);
   - build the setup files for head (reuse the cache when its inputs are unchanged).
2. **`diff`:**
   - compare the AST body hashes of base and head per node id;
   - `changed_nodes` = ids whose hash differs, plus ids added in head;
   - add 1-hop callers in head (the blast radius) as "affected" nodes;
   - save unified diff hunks of the changed files (`difflib`) for the change reader.
3. **`baseline`:**
   - for each changed or affected node that is a valid target (ranker rules, or any changed
     function) and has no saved suite whose `ast_hash` equals the **base** hash, run
     `protect_target` on the **base** snapshot (a runner started on `base/`) and save the
     suite;
   - use the target worker with `Send`, like the snapshot graph.
4. **`replay`:**
   - for each changed or affected node with a saved suite, run that suite module on **head**
     (one pool on `head/`);
   - every failing test with `failure_kind == "assertion"` is a behaviour change: parse
     `assert <expr> == <old>`, get the head value by re-running the test with that assert
     turned back into `observe(<expr>)` in observe mode (reuse `observe.py` in reverse), and
     record `{target, test_name, old_value, new_value}`;
   - errors in setup or collection on head are reported as "suite broken on head" notes.
5. **`intent`:**
   - group the behaviour changes by target and call
     `complete_structured("change_reader", ..., ChangeReaderOut)` once per group;
   - the input is the task statement, that target's diff hunks, its rule cards, and the list
     of changes (test name, the assert expression, old → new).

   Prompt `prompts/change_reader.md`:

   ```
   A coding agent changed an application to do this task: "<task_statement>".
   The tests below passed before the change and fail after it, because a value changed.
   For each, decide:
   - "intended": the task (or a documented rule shown) clearly calls for this new value;
   - "regression": the task does not call for it, or the new value breaks a documented rule;
   - "unclear": you cannot tell from the task and rules.
   Judge by the task and the rules, not by whether the new code looks reasonable.
   Answer JSON only: {"verdicts": [{"test_name": str, "verdict": "intended"|"regression"|"unclear", "reason": str}]}
   ```
6. **`update_and_hunt`:** a Send fan-out over the changed targets on **head**. Each worker:
   - for targets with any `intended` verdict, or with no suite: runs `protect_target` on head,
     then `save_suite` (this replaces the suite; record "suite updated" with the reason);
   - for targets with `regression` or `unclear` verdicts: **does not** update the suite;
   - runs `hunt_rule` for the target's rule obligations on head (new candidates).
7. **`triage` → `report`:** as in the snapshot graph. The report gains a **Behaviour changes**
   section first (regressions, then unclear, then intended), and the MCP output includes
   `verdicts`.

CLI: `python -m testpulse change <repo_path> --base <ref> [--head <ref>|WORKTREE] --task "<text>"`.

## Task 6 — Tests (Should)

- `test_ladder.py`:
  - each `assign_tier` row;
  - `structure_ok` false on an error kind;
  - `flags_for` cases (float, layer mismatch, repeated).
- `test_change_flow.py`, on mini_app in a temp git repo:
  1. commit v1; change one constant in a second commit;
  2. with scripted change_reader verdicts, check that the changed function is detected, its
     saved test fails on head with old/new values parsed, and an `intended` verdict triggers a
     suite update.
- `test_api.py` and `test_mcp_tools.py`: the tools are registered and call the service
  (service monkeypatched).

## Task 7 — Live regression demo (Should)

In a temp dir:
1. `git init` a copy of `fixtures/shoplite`, commit it as `base`.
2. Apply the N1 fix (answer key `fix`) and commit it as `head`.
3. Run `verify_snapshot` on the base commit first (to build the suite).
4. Run `verify_change --base <base> --head <head> --task "fix tax rounding to half-up"`.

**Expected:**
- the tax-related saved tests change and are labelled `intended`;
- no regression is reported;
- the N1 pinned rule test now passes.

Then make a third commit that also breaks shipping (change the 5000 threshold to 6000) with
the same task text. Expect that change to be labelled `regression`. Record both results in
PROGRESS.

## Task 8 — Precision in the eval (Should)

Extend `evals/score.py` to read `findings.json`. A finding is **true** if its pinned test
catches a seeded bug by the M4 rule. Report precision per tier and overall.

## Task 9 — Stretch

- **Confirm tests:** for a task that says it fixes something, the Writer writes tests for the
  claimed new behaviour, which must pass on head and fail on base (report it if not).
- **Schemathesis** contract checks for routes (no LLM), reported as separate findings with tier
  `medium`.

---

## Acceptance checklist

- [ ] `pytest` and `ruff check .` pass offline.
- [ ] Live on ShopLite: findings are tiered, and `report.md` contains all five sections.
      Per-tier counts (and precision, if Task 8 is done) are recorded in PROGRESS.
- [ ] `python -m testpulse serve`: `GET /health` is ok, `POST /runs/snapshot` starts a run,
      and `/runs/{id}/findings` returns it once it is done.
- [ ] From Claude Code with the MCP server registered, `verify_snapshot` on ShopLite returns
      findings and a report path.
- [ ] The N1-fix change is labelled `intended` with no false regression; the injected shipping
      break is labelled `regression` (Task 7, or the offline `test_change_flow.py` if there is
      no time for the live demo).
