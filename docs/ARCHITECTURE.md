# Architecture — Component 1

Plain code owns the flow; AI is used only inside small, capped steps. Each generated test is
born as one of two kinds (protect or bug-hunting), and the two kinds are checked differently.

```
 Coding agent ── MCP (stdio) ──┐
 Browser / curl ── FastAPI ────┴──► service.py ──► LangGraph workflow (one run)

 LangGraph snapshot workflow:
   prepare ─► rulebook ─► plan ─► (Send × N targets) target_worker ─► triage ─► report
                                         │ (max_concurrency = workers)
                                         ▼
   target_worker (plain Python, one warm sandbox from a pool):
     protect pipeline:  draft → Check 0 → observe-run → rewrite → stability runs
                        → coverage loop → mutant loop → contribution filter → suite store
     bug-hunting:       passing twin (observe) → blind oracle → pin → re-run → candidate?
```

| Stage | Milestone | AI used |
|---|---|---|
| prepare: snapshot, knowledge base, test setup files | M1 | `setup_writer` (once per repo) |
| rulebook: doc sections → rule cards | M2 | `rule_reader` (once per doc section) |
| plan: rank targets, build checklists | M2 | none |
| target_worker: protect tests | M3 | `writer`, `equiv_judge` |
| target_worker: bug-hunting tests | M4 | `writer`, `oracle` |
| triage + report, MCP, FastAPI, verify_change | M5 | `triage_judge`, `change_reader` |

## 1. Entry points

Both MCP and FastAPI call the same functions in `service.py`:

- **`verify_snapshot(repo_path, targets=None, profile=None)`**: check the code as it is now.
  Produces findings (bugs) and a saved protect suite (the baseline for later regression).
- **`verify_change(repo_path, base_ref, head_ref, task_statement)`**: check a change from base
  (code before) to head (code after). Re-runs saved tests on head, fills suite gaps, labels
  each behaviour change **intended**, **regression** or **unclear** using the coding agent's
  task statement, and bug-hunts changed functions. (M5)

## 2. Two kinds of test

| | Protect test | Bug-hunting test |
|---|---|---|
| Expected value comes from | today's output, recorded by the harness | a rule card, computed by the blind oracle |
| Must pass when written | yes | no; a failure is a candidate bug |
| Quality checked by | Check 0, stability runs, coverage, mutants, contribution filter | passing twin + blind answer + evidence ladder |
| Ends in | suite store | suite store if it passes; a Finding if it fails |

### The `observe()` mechanism

The Writer never types an expected value. Where an assertion would go, it writes
`observe(<expression>)`. The harness then:

1. runs the tests once in **observe mode** (env var `TESTPULSE_OBSERVE_FILE` set). The
   `observe` helper (fixed file `tp_helpers.py`) records `repr(value)` for each
   call, in order, per test;
2. **rewrites** each `observe(expr)` statement into `assert expr == <recorded literal>`.

Writer rules: `observe()` is a top-level statement of the test body (not inside `if`, `for`,
`while`, `with`, `try`); it takes one argument; the value must be a primitive literal type (int,
float, str, bool, None, or list/tuple/dict of these): e.g. `resp.status_code`, `resp.json()`,
`order.total_cents`. Expected errors use `pytest.raises`.

Before → after:

```python
@pytest.mark.obligations("O2", "O5")
def test_shipping_free_at_threshold(db_session):
    order = make_order(db_session, discounted_subtotal_cents=5000)
    observe(shipping_cents(order))
```
```python
@pytest.mark.obligations("O2", "O5")
def test_shipping_free_at_threshold(db_session):
    order = make_order(db_session, discounted_subtotal_cents=5000)
    assert shipping_cents(order) == 0
```

## 3. Prepare (M1 + M2)

**Snapshot + knowledge base (KB).** Copy the client repo into
`.testpulse/runs/<run_id>/snapshot/` (excluding `.git`, venvs, caches, `*.db`, `.testpulse`).
Build or update the v1 knowledge graph (functions, classes, routes, call edges, AST body
hashes) and the Qdrant code/doc index. Only files whose content hash changed are re-parsed and
re-embedded.

**Test setup files.** Three support files are written into the sandbox's tests dir for every
run:

- `conftest.py` (**fixed**, a constant in our code): star-imports `tp_setup`, registers the
  `obligations` marker, and defines an autouse `frozen_clock` fixture (time-machine, fixed
  instant `2026-01-15 12:00:00 UTC`, no ticking).
- `tp_helpers.py` (**fixed**): the `observe` helper.
- `tp_setup.py` (**written once per repo by `setup_writer`** from the KB's harness facts and the
  source of the models and database modules). It contains:
  - an in-memory SQLite engine with `StaticPool`;
  - a `db_session` fixture;
  - a `client` fixture: FastAPI `TestClient` with `app.dependency_overrides[<db dependency>]`
    pointing at the test session;
  - one factory `make_<model_snake>(db, **overrides)` per ORM model, with valid defaults;
  - `auth_headers(db)` if the app has an auth dependency.

`tp_setup.py` is accepted only when the smoke test passes in the sandbox. The smoke test is
plain-code generated: it creates one row with every factory and calls
`client.get("/openapi.json")`. Up to 2 repair rounds. It is cached by the hash of its inputs.
Generated tests import what they use: `from tp_helpers import observe`,
`from tp_setup import make_order`.

**Rule Book.** Doc files are split into heading sections. For each section with body text, one
`rule_reader` call returns 0..n **rule cards**:
- the verbatim quote;
- a plain statement;
- worked examples (input → output, copied from the doc);
- the layer (`service`/`api`/`db`);
- linked functions, each with a confidence.

The rule reader sees the section and candidate functions as **signature + docstring only**.
Cards are cached by the section's text hash. The doc search index stays; the Rule Book is a
structured layer on top of it.

## 4. Plan (M2, no AI)

**Ranking.**
- Candidates: non-test functions and methods, plus route handlers.
- Excluded:
  - generator dependency providers (functions that `yield` a session);
  - functions with complexity ≤ 1 and fewer than 6 lines;
  - private helpers (`_name`) with no linked rule;
  - the client's own tests.
- `score = complexity × (1 + direct_rules + 0.5 × inherited_rules) × (1 + log2(1 + n_callers))`.

  An *inherited* rule is a rule linked to a function the target calls directly.
- Route handlers (detected by v1 `entry_points.py`) get scope `integration`; everything else gets
  scope `unit`. Keep the top `TESTPULSE_MAX_TARGETS`.

**Checklist (obligations).** Built from the target's source with stdlib `ast`:

| Kind | Created from | Closed when |
|---|---|---|
| `branch` | each `if`/`elif`/`while`: one obligation per side (ternaries are skipped; line coverage cannot see them) | true side: first line of the body ran in a kept test; false side: first line of `else`/`elif` ran, or (no else) the suite-level branch arc from the `if` line to the next statement was executed |
| `boundary` | each comparison whose one side is a numeric literal or an UPPER_CASE name | both boundary mutants of that comparison (`<`↔`<=` / `>`↔`>=`, or `==`↔`!=`) are killed |
| `raise` | each `raise X(...)`; in routes also `HTTPException(status_code=N)` | a kept passing test tagged with it uses `pytest.raises(X)` (or checks status N) and covers the raise line |
| `rule` | each rule card directly linked to the target: one per worked example, else one | its pinned test passes (closed) or fails (status `finding`) |

Statuses: `open`, `closed`, `infeasible` (loops tried, not reachable; reason), `waived`
(reason), `finding`. A target is done when nothing is `open` or its budget is spent (open items
are then reported, never hidden).

## 5. Context given to the Writer

The Writer sees the code because it must call it correctly. The prompt is ordered most stable
first, so provider prefix caching works:

1. role instructions and tool schemas;
2. `tp_setup.py` summary (fixture and factory names with signatures);
3. the module's rule cards;
4. target source with line numbers;
5. **direct callees**: signature + docstring, full source if ≤ 40 lines;
6. **direct callers**: only the lines that call the target;
7. module constants and classes used (v1 code facts);
8. the obligations to cover now;
9. feedback from the last round.

Anything else is fetched with tools (`get_symbol`, `get_constant`, `get_callers`,
`get_callees`, `find_routes`, `search_docs`, `search_code`), capped at 6 calls per Writer call.
Neighbours are included one hop away and summarised. Bigger prompts do not make better tests,
only slower ones.

## 6. Protect tests (M3)

1. **Draft.** The Writer gets the branch/boundary/raise obligations and writes one test module.
   Each test is tagged `@pytest.mark.obligations(...)`.
2. **Check 0.** Static checks with stdlib `ast` (list in M3). Failing tests go back to the
   Writer with the reason.
3. **Observe-run.** Errors in setup, collection or test code go to the **fix-setup loop**.
   Non-primitive observed values get feedback. Then `observe()` is rewritten into asserts.
4. **Stability runs.** The new tests run together with the target's already-kept tests,
   `stability_runs` times, each with a different random order. A test that does not pass every
   time is flaky and is dropped.
5. **Coverage loop.** Uncovered target lines and branch sides go to the Writer, and new tests
   repeat steps 2–4. The loop stops when no `branch` obligation is open, when a round adds no
   line, or at the round cap.
6. **Mutant loop.** Mutants are made on covered target lines. Each mutant runs only against
   the tests that cover its line. Survivors go to `equiv_judge`; real survivors go to the
   Writer, and new tests repeat steps 2–4. The loop stops when nothing survives, when a round
   kills nothing new, or at the round cap. A single test is never rejected because a mutant
   survived.
7. **Contribution filter.** Greedy: keep a test only if it adds a line, a kill or an obligation
   that the already-kept tests lack.
8. **Save** to the suite store, keyed by `(node_id, ast_hash, rule_hash)`.

## 7. Bug-hunting tests: pass-then-pin (M4)

1. **Passing twin.** For each open `rule` obligation, the Writer sees the code and the rule
   card. It writes the setup and the call, ending in exactly one `observe(expr)`, preferably on
   the rule's worked-example inputs. The twin goes through Check 0 and the observe-run, and
   must pass every stability run. Setup errors get one fix round; if they persist, the
   obligation becomes `infeasible`.
2. **Blind oracle.** Its prompt builder accepts only:
   - the rule card;
   - the test source, with the observed line shown as `observe(<VALUE TO PREDICT>)`;
   - the target's signature and docstring.

   It returns `applicable`, `expected` (a JSON value), `derivation` and `from_example`. If
   `applicable` is false, the obligation becomes `waived`.
3. **Pin.** `observe(expr)` is replaced by `assert expr == <expected>`, with the comments
   `# Rule R-xx (<doc location>): <derivation>` and `# Observed on current code: <value>`. The
   test then runs again:
   - **Same value:** the obligation is closed and the test joins the suite.
   - **Different value:** the test is re-run to confirm. A confirmed failure becomes a
     **Candidate**, and the obligation becomes `finding`. A pinned test is never sent back to
     the Writer.

## 8. Evidence ladder (M5)

Steps 1–4 are plain code.

1. **Structure.** The passing twin was stable, and the failure kind is `assertion` with its
   first frame in the test file. If not, this is Problem A (a test fault) and is not reported.
2. **Answer strength.**
   - `example`: `from_example` is true;
   - `consistent`: 3 oracle samples agree (2 extra calls, made only now);
   - `single`: only one sample was taken;
   - `split`: the samples disagree.
3. **Localisation.** The first project frame, plus the target's line that produces the value
   and the constants it reads.
4. **Flags.**
   - **False-alarm flags:**
     - the value type is float, or it looks like a timestamp or id;
     - the rule's layer doesn't fit the target's scope;
     - link confidence < 0.6;
     - another card on the same function contradicts this one.
   - **Real-bug flags:**
     - ≥ 2 pinned tests on the same rule fail;
     - the expected and observed values differ only at a documented boundary or example.
5. **Triage judge.** Sees the test, the failure, the rule quote, the localisation and the
   derivation. Never the Writer's conversation. Returns a score in −1..1 and a reason.

| Tier | Condition |
|---|---|
| `confirmed` | strength `example`, judge ≥ 0.5, no false-alarm flag |
| `high` | strength `example` or `consistent`, judge ≥ 0.5 |
| `medium` | judge between −0.5 and 0.5, or strength `single` |
| `needs_decision` | strength `split`, or judge ≤ −0.5 while strength is `example`/`consistent` |
| dropped (logged as Problem A) | judge ≤ −0.5 and a false-alarm flag and strength not `example` |

## 9. Mutants (M3)

Our own AST mutator, extended from v1's `generate_logic_mutants`. It mutates only covered lines
inside the target function. Each mutant replaces **one AST node's source segment** in the file,
using the node's line and column offsets and `ast.unparse` of the mutated node, so the rest of
the file is unchanged. Operators:

| Name | Change |
|---|---|
| `ROR` | `<`↔`<=`, `>`↔`>=`, `==`↔`!=` |
| `AOR` | `+`↔`-`, `*`↔`//`, `/`↔`*` |
| `CONST` | an int literal in a comparison or arithmetic expression: n → n+1 |
| `LOGIC` | `and`↔`or`; `not x` → `x` |
| `RETURN` | `return <expr>` → `return None` (only where expr is not already None) |
| `CALLDROP` | an expression statement that is a call → `pass` |

Mutants are applied in the sandbox's working copy and restored from a pristine copy.

## 10. AI roles

| Role | Job | Sees | Never sees | Reasoning |
|---|---|---|---|---|
| `setup_writer` | `tp_setup.py` (fixtures, factories), repairs | harness facts, models and DB module source, errors | business logic | on |
| `rule_reader` | doc section → rule cards | section text, candidate signatures and docstrings, routes | function bodies | on |
| `writer` | tests: draft, coverage, mutant, setup fix, passing twin | target code and context (§5), tools, feedback | oracle answers | **off** |
| `oracle` | documented expected value | rule card, test with the value hidden, signature, docstring | body, observed value | on |
| `equiv_judge` | is this mutant equivalent? | original vs mutated function | tests | off |
| `triage_judge` | real bug or bad test? | test, failure, quote, localisation, derivation | Writer chat | on |
| `change_reader` | intended vs regression | diff, task statement, rule cards, old/new values | — | on |

## 11. Loops and profiles

Profile `standard` is the default. Every loop also stops early when a round adds nothing.

| Setting | quick | standard | thorough |
|---|---|---|---|
| `fix_setup_rounds` | 1 | 2 | 2 |
| `stability_runs` | 1 | 2 | 3 |
| `coverage_rounds` | 1 | 2 | 3 |
| `mutation_max` (0 = off) | 0 | 10 | 15 |
| `mutation_rounds` | 0 | 1 | 2 |
| `oracle_samples_on_failure` | 1 | 3 | 3 |

**Budgets.** Each run has `TESTPULSE_RUN_BUDGET_USD` and `TESTPULSE_RUN_TIME_LIMIT_SECONDS`.
When a target worker starts, it gets `remaining ÷ targets not yet started`. If the share runs
out mid-target, the target is closed and its open obligations are listed.

## 12. Harness

- **LangGraph workflow** (`workflow/`). One `StateGraph` per entry point:
  - **Snapshot graph:** `prepare → rulebook → plan → fan-out via Send(target_worker) → triage →
    report`.
  - **Change graph:** added in M5.
  - **State** holds only JSON-friendly values: ids, paths, and dicts from `model_dump()`.
    Heavy data stays in the ledger and on disk.
  - **Checkpointing:** `SqliteSaver` at `.testpulse/checkpoints.db`, with `thread_id = run_id`,
    so an interrupted run can resume.
  - **Fan-out:** parallelism comes from `config={"max_concurrency": workers}`.
  - Each `target_worker` acquires one warm sandbox from a pool and returns it when done.
- **FastAPI** (`api/`) exposes runs, findings, reports and suites over REST, and starts runs as
  background tasks.
- **MCP server** (`mcp_server.py`, FastMCP over stdio). Same `service.py` functions.
- **Run ledger** (SQLAlchemy, `.testpulse/ledger.db`, WAL). Records runs, targets,
  obligations, LLM calls, the LLM cache, sandbox runs, mutants, suite tests and findings. Used
  for reports, resume and the FYP's cost and time numbers.
- **LLM router.** litellm; ordered model list per role; failover with backoff; a capability
  registry per model; structured output validated by Pydantic with one repair turn; responses
  cached in the ledger; cost, tokens and latency logged per call; budget checked before each
  call.
- **Sandbox.** One **warm container per worker per run**:
  1. start it once with all isolation flags;
  2. copy the snapshot in once;
  3. run each batch with `docker exec`;
  4. copy reports out;
  5. remove the container at the end of the run.
- **Prompts** live in `src/testpulse/prompts/*.md`, rendered with `str.format`-style fields.

## 13. Worked example (ShopLite bug N1)

ShopLite's docs say: *"Tax is 8%, rounded half-up: 1007 → 81."* The code truncates:

```python
TAX_RATE_BPS = 800
def tax_cents(taxable_cents: int) -> int:
    return taxable_cents * TAX_RATE_BPS // 10_000
```

1. **Rule Book:** card `R-3f9a1c-1`, quote "Tax is rounded half-up to the nearest cent",
   examples `[1006 → 80, 1007 → 81]`, layer `service`, linked to `app/services/pricing.py::tax_cents`
   (confidence 0.9).
2. **Plan:** `tax_cents` has complexity 1, but it has a direct rule, so it is not excluded.
   Obligations: `O1 rule R-3f9a1c-1 example 1`, `O2 rule R-3f9a1c-1 example 2`. There are no
   branches.
3. **Protect:** the Writer drafts `observe(tax_cents(10_000))`, and the observe-run records
   800 → `assert tax_cents(10_000) == 800`. The mutants `* → //` and `// → *` are killed. The
   suite is saved. It also locks in today's behaviour, wrong values included; that is expected.
4. **Bug-hunting O2:** the twin is `observe(tax_cents(1007))` and records 80. The oracle sees
   the card and `observe(<VALUE TO PREDICT>)` and returns 81, with the derivation
   `1007 × 8% = 80.56 → half-up → 81` and `from_example=true`. Pinned: `assert tax_cents(1007) == 81`.
   It fails twice, so it becomes a Candidate.
5. **Ladder:**
   - structure is ok;
   - strength is `example`;
   - localisation: `pricing.py:42`, reading `TAX_RATE_BPS`;
   - no false-alarm flags;
   - the judge returns 0.9.

   Result: Finding, tier `confirmed`.
6. **Later, `verify_change`** with the task "fix tax rounding to half-up": the saved test
   `tax_cents(1007) == 80` now gets 81. `change_reader` marks it intended, the target's protect
   tests are regenerated on head, and the pinned rule test now passes.

## Glossary

- **Target:** one function or route handler under test.
- **Obligation:** one checklist item a test must prove (branch, boundary, raise, rule).
- **Rule card:** one business rule extracted from the docs.
- **Observe-run:** running tests so that `observe()` records today's values.
- **Mutant:** a copy of the code with one small deliberate change. **Killed:** some test
  failed on it. **Equivalent:** it behaves exactly like the original, so it can't be killed.
- **Candidate / Finding:** a failing pinned test before / after the evidence ladder.
- **Problem A / Problem B:** a fault in the test / a real bug in the app.
- **Base / head:** the code before / after a change.
