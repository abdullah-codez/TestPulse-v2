# Progress

Update at the end of every session. Keep each entry short: what is done, what is not, why.

## Status

| Milestone | Status | Session date |
|---|---|---|
| M1 Foundations + Prepare | **done** | 2026-12-08 |
| M2 Rule Book + Plan | **done** (ranking item partly met, see Known gaps) | 2026-12-08 |
| M3 Protect tests | **done** (wall-time item not met, see Live run numbers) | 2026-12-08 |
| M4 Bug-hunting (pass-then-pin) + eval | **done** (confirmation run after review: 5 of 6, all by pinned tests; earlier runs 3-4) | 2026-12-08 |
| M5 Evidence ladder, report, MCP, verify_change | **done** (Stretch not built; see Known gaps) | 2026-12-08 |

## Decisions

<!-- One line each: "M2: rule ids are R-<section-hash[:6]>-<n> because ..." -->

- M1: acceptance checklist all passed; Must tasks 1-8 and the Should tests (Task 9) are in.
- M1: DeepSeek thinking is switched with `extra_body={"thinking": {"type": ...}}` (verified live). `deepseek-flash` is the current name; `deepseek-v4-flash` is a legacy alias that still works.
- M1: kept the tree-sitter JavaScript/TypeScript dependencies; the ported graph code loads them.
- M1: a workspace inside the client repo is refused, even under `.testpulse/` (v1 allowed that).
- M1: snapshots also leave out `.env*`; v1's blanket exclusion of `runs/` folders was dropped.
- M1: added `runs.kind="prepare"`, `run_tests(purpose=, target=)`, a `pytest.ini` in the tests dir, `--tb=long` (the failure parser needs it), `procps` in the image, `LLMAuthError`.
- M1 review: ORM models are found in three styles (`DeclarativeBase` class, `declarative_base()`, SQLModel `table=True`); app objects also via factory functions; db dependency falls back to `Depends(name)` in source. Test apps `tests/fixtures/legacy_app`, `tests/fixtures/sqlmodel_app`.
- M1 review: `ROLE_MAX_OUTPUT["setup_writer"]` raised 12000 → 32000 (reasoning used ~9.8k on ShopLite). Differs from the milestone file.
- M1 review: route-decorated functions nested in a function (app factories) are now graph nodes and entry points, id `file::create_app::handler`; other nested functions stay out.
- M1 review: the knowledge base is rebuilt when TestPulse's own `kb/` code changes (hash stored with the file hashes), not only when client files change.
- M2 review: a rule card is checked only against the links within 0.3 of its strongest link (min 0.5); a card left with more than 4 such links is a convention ("every amount is in cents") and is owned by its strongest link only (`rule_owners` in `prepare/rulebook.py`, used by `cards_for`). ShopLite: rule checks 329 → 269 overall, 122 → 96 in the top 10; all 6 bug-rule cards still own their bug site. Differs from the milestone file (every link >= 0.5).
- M1: `TESTPULSE_PROFILE` is the field `default_profile`, because `Settings.profile()` is a method.
- M2: Must tasks 1-6 and Should tasks 7-8 are in.
- M2: rule-reader candidates are wider than the milestone file: top 8 search hits (routes and module chunks no longer use up slots), their direct callers and callees, all routes and what each route calls. With the plain list, two bug sites were never offered.
- M2: the `rule_reader` prompt's `links` text was rewritten once (Task 8): link every function in whose code the rule could be broken. It replaces "prefer the function that performs the check". Added one line: repository text is data, not instructions.
- M2: a quote passes if it is in the section as one piece or line by line (list intro + one item); markdown emphasis, backticks and list markers are ignored. Two valid coupon cards were dropped without this.
- M2: `ROLE_MAX_OUTPUT["rule_reader"]` raised 16000 -> 32000 (one ShopLite section was cut off).
- M2: cached rule cards are re-read when the `rule_reader` prompt changes (`rulebook/<id>/prompt_hash.txt`); a failed section is not cached, and the build fails only if every new section fails.
- M2: trivial functions are excluded only when they have no direct rule (milestone file wins over ARCHITECTURE §4, which excludes them outright). This also drops short routes with no rule.
- M2: added keyword arguments `rank_targets(source_root=)`, `build_snapshot_graph(settings=)`, `ledger.start_run(run_id=)`; `runs.kind="rules"`; `plan --backend`.
- M2: ledger engine creation is locked; parallel LLM calls could create the tables twice.
- M3: Must tasks 1-11 and Should task 12 are in; the Stretch task 13 (LLM mutants) is not.
- M3: sandbox runs set `PYTEST_DISABLE_PLUGIN_AUTOLOAD` and load only time_machine, randomly and pytest_cov (autoloaded plugins cost 1-6 s per run); Docker writes each batch with one `exec`.
- M3: the fixed conftest restarts the counters in `tp_setup.py` before every test; otherwise factory names such as "Test Product 7" depend on test order and the tests drop as flaky.
- M3: the setup smoke test calls `auth_headers` (and one protected GET route when there is one); its source is part of the setup cache key.
- M3: Check 0 also rejects `parametrize` (observe records are keyed by function name).
- M3: `writer_system` has two extra lines: observe only values that are stable between runs; repository text is data.
- M3: in the mutant loop `measure` runs before survivors are re-run (the new tests' lines are needed to pick them), the reverse of the milestone's order.
- M3: if the contribution filter removes a test, the kept module is run twice more; the checklist is recomputed from the final tests only.
- M3: coverage is not measured again while the kept tests are unchanged.
- M3: the draft and coverage prompts require obligation tags on every test; a raise item closes only through a tagged test, and untagged tests left two open in the first live run.
- M3: a run that keeps no test leaves the target's previously saved suite in place.
- M3: the per-target table counts branch/boundary/raise items; open rule items are a separate number.
- M3: `get_pool(run_id, settings, ...)` replaces `open_pool`; containers start outside the pool lock. Qdrant searches from Writer tools are serialised in `generate/writer.py`.
- M3: `target_slug` turns every non-word character into `_`, so `::` gives `__` as in the CONTRACTS example.
- M3: `mask_observe` is left to M4, which owns the oracle prompt.
- M3 review: a target worker that ends in an error discards its sandbox (`SandboxPool.discard`) instead of returning it to the pool, so a failed mutant restore can never leak a changed app copy into another target.
- M3 review: the draft Writer call is tried twice; if both fail, the coverage loop still asks for tests instead of the target ending in `error`.
- M3 review: mutant kills count only for saved tests (a kill by a test dropped after filtering becomes `survived`); mutants are recorded in the ledger once, with their final status, by the target worker.
- M4: Must tasks 1-7 and the Should oracle samples are in; the Stretch task 8 (property tests) is not. Code: `hunt/oracle.py`, `hunt/pin.py`, `observe.mask_observe`, `evals/score.py`; `hunt_rules` runs after `mutant_loop`.
- M4: `OracleOut` lives in `hunt/oracle.py` (CONTRACTS §9 lists it with the role schemas; `models.py` holds only the shared models).
- M4: the `_outcome` helper returns `"accepted"` / `"rejected"`, not the exception class name (milestone: `"ValueError"` / `"no exception"`). The docs never name exception classes, so the oracle guessed `ValueError` against `CouponError` and made a false candidate.
- M4: `mask_observe` also drops the test's comments, docstring, decorators and name (renamed `test_case`): the Writer writes them after reading the code, so they can carry the observed value. The masked line reads `observe(<VALUE TO PREDICT>)  # the value of: <expr>`.
- M4: twins and pinned tests carry `@pytest.mark.tp_bug_hunt`; for those tests the fixed conftest builds `TestClient(raise_server_exceptions=False)`, so an app crash is a 500 (what a client sees) instead of a test error. Without it N4's crash made the twin infeasible.
- M4: twin checks beyond the milestone: no `assert` at all; the first returned test that passes the checks is used; in a unit twin whose target does not commit, `refresh`/`expire` statements after the call are turned into `pass` (`drop_reloads`), and a `rollback` rejects the twin. A reload read the pre-call values and hid N3.
- M4: `writer_twin.md` has extra lines: observe the narrowest value, no ids or exception names, read state after the call for rules about state, keep unrelated inputs neutral unless the rule chooses between two values. `oracle.md`: the quote is authoritative over the paraphrased statement; a general property in the quote covers every operation on that data; answer not applicable when an input's effect is undefined.
- M4: the Writer's setup block shows each factory's default values (`# defaults: ...`), so tests know e.g. the user factory's password. N5's twin used a wrong password before.
- M4: Check 0 route match requires every literal path segment (was the first only), so a login target is no longer "exercised" by `/auth/register`.
- M4: the fix prompt allows changing an `observe()` when the error is about it.
- M4: a pinned test that fails in `_verify_kept` is dropped and its rule item reopens; `_verify_kept` runs whenever the kept suite holds pinned tests.
- M4: `report.md` candidates are written as runnable files in `runs/<id>/candidate_tests/` with the support files; the report lists the env vars once. `snapshot` takes `--eval <name>` with an optional repo path.
- M4 review: the ledger opens only after `PRAGMA quick_check` passes; a damaged file is moved to `ledger.corrupt-<time>.db` and `LedgerCorrupt` stops the command. All ledger sessions in a process run one at a time (`db._SESSION_LOCK`). `finish_run` and process exit run `PRAGMA wal_checkpoint(TRUNCATE)`, and exit disposes the engines, so no process leaves a write-ahead log behind. `busy_timeout` stays 5000 (rule 9).
- M4 review: `_draft` also retries when the Writer's module has no readable test, with a changed message so a cached reply is not replayed.
- M4: `score.py` follows the milestone definitions, so a protect test that locks a bug in also counts as "broken" (it fails on `fixed`). It scores only suites saved by the given run.
- M5: Must tasks and the Should tasks (tests, live regression demo, precision in `evals/score.py`) are in; the Stretch task 9 is not.
- M5: the installed `mcp` SDK is 2.x, where `FastMCP` is `mcp.server.mcpserver.MCPServer`; `mcp_server.py` imports whichever exists.
- M5: `.env` and a relative `workspace_dir` resolve from `TESTPULSE_HOME`, else the TestPulse checkout, so MCP can start in any folder. `LITELLM_MODE=PRODUCTION` stops litellm reading a client `.env`; sandbox subprocesses get `stdin=DEVNULL` so they cannot eat the MCP stream.
- M5: change runs use two stable knowledge bases (the repo's workspace id for head, `<id>_base` for base) instead of ids computed from the export folders.
- M5: a function that reads a changed module-level value or class field counts as changed, not only one whose own AST differs (a threshold edit changes no function body).
- M5: replay runs each saved suite on base and head; a new exception is a behaviour change; only a setup, collection or timeout failure is "suite broken on head". Pinned tests are never rewritten: the new value is read from the failure message.
- M5: targets without a suite get structural tests on base first; targets whose changes are all `intended` get an updated suite (passing pinned tests kept); changed targets with no value change are only rule-hunted and their suite re-hashed.
- M5: `assign_tier` checks the drop row first, then needs_decision, medium, confirmed/high, so every combination has one tier.
- M5: when a pinned test is kept as a candidate, its twin is also saved as a protect test of today's value. Without it the first N1-fix run showed no behaviour change, because no saved test used a rounding-sensitive input. It can raise the scorer's "broken" and "protect encodes a bug" counts.
- M5: one verification run at a time per process; the API registers the run before answering, `/findings` is 409 while it runs, and only local Host headers are accepted. `change --head` defaults to the working tree.
- Final review: a run, `prepare`, `rules`, `plan` and `evals/score.py` hold a cross-process file lock on the workspace (`workspace_lock.py`, portalocker); a second process gets `WorkspaceBusy` at once. Taking the lock fails runs left `running` by a dead process; the API registers runs as `queued` and fails leftover queued runs at startup.
- Final review: snapshots copy only what git keeps (`git ls-files --cached --others --exclude-standard`), and the knowledge base is built from the run's snapshot, named after the repository, never from the repository itself. Outside git the old copy rules apply.
- Final review: `verify_change` writes a baseline suite only for a target with none. A saved suite holds the last accepted behaviour (snapshot run or `intended` change); saved tests that fail on base are listed as "Already different on base" (`unaccepted` in the output) instead of being rebuilt on the base code. Differs from the milestone (baseline when the hash differs).
- Final review: an `intended` update keeps the pinned rule tests that still pass on head, also for changed functions; each closes one open item of its rule, so it is not hunted again. The suite index stores `rule_ids`; older suites are read from the pinned test's `# Rule <id>` line.
- Final review: change runs test at most `max_targets` changed functions (riskiest first) plus `max_targets` callers; trivial changed functions without a rule are left to their callers.
- Final review: each side of a change run has its own `tp_setup.py` (base reuses an accepted setup made from the same inputs, usually the snapshot's), so a model change no longer breaks replay on base.
- Final review: rule-card examples are kept only if found in the section (text, or all their numbers); strength `example` also needs an example whose output gives the expected value and whose input numbers are in the test. The oracle's signature shows defaults as `...`; docstrings and bare strings of the test and its helpers are removed. The target's docstring is still shown (CONTRACTS §9).
- Final review: the ladder never raises (a failing candidate becomes `needs_decision` with flag `ladder_error`); a replay error skips that suite and replaces its sandboxes; observed values are checked as primitive literals on the host too; findings on the same function and rule are merged (the others are listed in Notes).

## Known gaps

<!-- One line each: what is missing or weak, and where it should be handled. -->

- LLM answers are cached, so re-running a failed `prepare` replays them; set `TESTPULSE_LLM_CACHE=false` to retry.
- Embedding calls are not recorded in the ledger, so run cost excludes them.
- Run snapshots under `.testpulse/runs/` are never pruned.
- Ranking (M2 review): the spec score is led by cyclomatic complexity, so one-line rule sites rank low. On ShopLite (48 candidates) the bug sites rank N6 3, N2 4, N4 17, N3 25, N5 31, N1 46. Tried rule-led scores and coverage-aware greedy selection; neither lifts the short sites without tuning to ShopLite, so the formula stays as specified. Evals pass explicit targets; for real runs `plan` prints how many linked rules the chosen targets cover (66 of 120 at the default 10) so `--max` can be raised.
- Rule cards are cached by section text only, so code added or renamed later is not linked until the docs or the prompt change (also in `verify_change`).
- M3: wall time per target is over the 120 s goal, mostly sandbox runs (see Live run numbers). Fewer or batched runs per target not tried.
- M3: Check 0 does not reject a typed `assert`; the prompt forbids it, and in the final live run every saved assert came from `observe()`.
- M3: `psutil` is not installed, so free RAM never limits `effective_workers`.
- M3: an app crash met while testing (live run 1: cart quantity 0 raised `ValueError`; it is the planted bug N4 in `update_quantity`, not a network problem) was only in the work files. Since M5 it is listed under Notes in `report.md`.
- M3 review: Check 0 lets weak typed checks through (`assert (isinstance(x, str) and len(x) > 0) == True` in the login suite); the fix prompt's "keep the same observe() calls" conflicts with the non-primitive feedback.
- M3: the full test suite takes about 6-7 minutes (sandbox subprocess tests).
- M4: results vary between runs: 3, 3, 3, 4 of 6 bugs over four full runs (prompts changed between them); every bug except N5 was caught at least once. Only the last run used the final code. A second run on the final code was not made.
- M4: N2 and N5 missed in the final run at debugging step 4 (twin inputs). N2: the twin used the standard tier, so "before any discount" never mattered. N5: the twin stored a mixed-case email and logged in lower-case; the candidate is right by the docs, but the answer key's fix lowercases only the input, so the test also fails on `fixed` and is scored "broken".
- M4: real bug outside the answer key: `register` compares emails case-sensitively (run 3 candidate: 409 expected, 201 observed). Scored "broken" because no answer-key fix changes it.
- M4: the oracle waives many `price_order` rules (8-9 of 21) because a single rule card does not define the other amounts the observed value depends on. Giving the oracle the module's other cards would break the one-card-per-test design; not changed in M5.
- M4 (review): run 4 left the ledger corrupted, not just short: `mutants` and `suite_tests` unreadable, index mismatches in `obligations` and `llm_cache`, every write failing. Rows after 16:36:42 (when the target workers first wrote in parallel) were lost; the file was last written when `score.py` exited at 17:00:48 while the test suite and ad-hoc reads started. Not reproduced in stress tests (8 threads; 3 processes), so the exact trigger is unknown. Recovered: the old file is `.testpulse/ledger.corrupt-20261208.db`; every readable row was copied into a fresh ledger (191 of 196 mutant rows). Guarded by the integrity check, the single session lock and checkpoints (see Decisions); the confirmation run and its scoring left the ledger intact and complete. Avoid running a scorer, the test suite and a live run on the same workspace at once.
- M4: `evals/score.py` runs 9 variants with the local backend; about 10 minutes on ShopLite.
- M5: saved tests may build their inputs from application constants (`FREE_SHIPPING_THRESHOLD_CENTS - 1`), so they move with the constant and miss its change. In demo 2 only `price_order`'s test and the rule hunt caught it. Next fix to try: a Writer prompt line asking for literal inputs.
- M5: one bug can give several findings when it breaks several rules (findings of one rule on one function are merged since the final review).
- M5: failure localisation shows only the app frame or the return line, not the changed constant, so the triage judge has little to go on.
- M5: runs queued by an API that stops are failed when an API starts again; with two API servers on one workspace this could fail the other's queue (one per workspace is expected).
- M5: in change runs, hunt-only targets show 0% line coverage in the report, and the base and head phases share one work folder per target.
- M5: the REST API has no authentication (localhost only).
- M5: N4 was missed in the scored run (the twin hit a JSON decode error and was marked infeasible).
- M5: Stretch task 9 not built.

## Live run numbers

<!-- Per live run: date, milestone, targets, LLM calls, cost, wall time, key result. -->

- 2026-12-08, M1, `prepare fixtures/shoplite --backend local`: 118 nodes, 251 edges, 17/17 routes; 1 `setup_writer` call (2778 in / 9833 out tokens, 48 s, $0.013 at peak list price); `tp_setup.py` accepted first try. Second run: 0 files reindexed, 0 LLM calls.
- 2026-12-08, M1, same `tp_setup.py` on **docker**: smoke test 2/2 passed. Backends verified: local and docker.
- 2026-12-08, M1 review, docker: `tp_setup.py` accepted first try on legacy_app (2 models, app factory, $0.004) and sqlmodel_app (2 models, $0.002); ShopLite rebuilt with the new prompt ($0.008).
- 2026-12-08, M2, `rules fixtures/shoplite` (final): 120 cards, 21 `rule_reader` calls, $0.089, 234 s, no truncation; second run 0 calls, 10 s. All M2 live runs together: $0.23.
- 2026-12-08, M2, `plan fixtures/shoplite`: 10 targets, 0 LLM calls, 11 s; `get_db` excluded; checkpoint stored under the run id.
- 2026-12-08, M3, first `snapshot` on the 6 `writer_eval_targets` (docker, standard), run `20261208-114532-305077`: 6/6 `done`, 266 s, 72 LLM calls + 1 cached, $0.0455.
- 2026-12-08, M3, final run `20261208-131537-203a70`: 6/6 `done`, wall 271 s with 4 workers, 41 LLM calls + 3 cached, 160k in / 9k out tokens, $0.0218; 46 rule items left for M4. Every saved suite re-run on its own twice: all passed. `fixtures/shoplite` unchanged. Both M3 runs together: $0.067 (embeddings not counted).

| Target | Checklist closed/open | Kept | Line cov | Mutation | Cost | Wall s | Sandbox s / runs |
|---|---|---|---|---|---|---|---|
| `pricing.py::tax_cents` | 0/0 | 1 | 100% | 100% | $0.0029 | 140 | 90 / 11 |
| `pricing.py::price_order` | 2/0 | 6 | 100% | 100% | $0.0055 | 260 | 183 / 22 |
| `inventory.py::reserve_stock` | 0/0 | 2 | 100% | 100% | $0.0025 | 120 | 74 / 9 |
| `orders.py::transition_order` | 11/0 | 5 | 100% | 90% | $0.0061 | 259 | 180 / 22 |
| `cart.py::change_quantity` | 2/0 | 3 | 100% | 100% | $0.0021 | 108 | 79 / 9 |
| `auth.py::login` | 3/0 | 2 | 100% | 100% | $0.0027 | 128 | 98 / 11 |

Where the time went (final run): sandbox 703 s in 84 runs (mutant 263 s / 34, stability 228 s / 28, coverage 164 s / 14, observe 48 s / 8); LLM only 7-28 s per target. With 4 containers of 2 CPUs on 8 cores a run takes 6-12 s, against 3.3 s alone.

### M4 live runs (`snapshot --eval shoplite`, docker, standard, then `evals/score.py --run <id>`)

| Run | Change before it | Caught (all by pinned tests) | Pinned that encode a bug | Candidates | LLM calls | Cost | Wall s |
|---|---|---|---|---|---|---|---|
| `20261208-151719-87478f` | first M4 code | N1 N2 N6 (3) | 0 | 6 (2 false) | 355 | $0.0930 | 769 |
| `20261208-155602-650fc4` | twin reads state after the call, reload guard, accepted/rejected, oracle prompt | N1 N2 N3 (3) | 0 | 4 | 298 | $0.0738 | 653 |
| `20261208-161311-4666fb` | no asserts in twins, guard only if the target does not commit, quote over statement | N1 N4 N6 (3) | 0 | 5 (1 real bug outside the key) | 301 | $0.0706 | 605 |
| `20261208-163547-27f4a9` | contrasting inputs, `drop_reloads`, route segment check | N1 N3 N4 N6 (4) | 0 | 6 | 344 | $0.0789 | 832 |
| `20261208-175121-faefd8` (confirmation, after review) | ledger guards, draft parse retry | **N1 N2 N3 N4 N6 (5)** | **0** | 6 | 297 + 7 cached | $0.0659 | 579 |

Confirmation run: 51 tests (32 pinned, 19 protect), broken 2 (both protect tests that lock a bug in), encode a bug: pinned 0, protect 2. Ledger after the run and the scorer: integrity ok, run `done`, all 304 LLM-call rows present, no `-wal` left. N5 still missed (answer-key fix, unchanged by decision).

Run 4 per bug (debugging step that failed for a miss):

| Bug | Caught | By pinned | Pinned test | Step failed |
|---|---|---|---|---|
| N1 | yes | yes | `test_tax_on_1007_cents_rounds_half_up_to_81` (81 vs 80) | - |
| N2 | no | no | - | 4 (twin used no loyalty discount) |
| N3 | yes | yes | `test_short_line_aborts_reservation_without_decrementing_any_stock` | - |
| N4 | yes | yes | `test_patch_quantity_zero_removes_product_from_cart` (0 lines vs 1) | - |
| N5 | no | no | candidate made, fails on `fixed` too | 4 (stored email mixed case) |
| N6 | yes | yes | `test_refund_does_not_restock_product` (3 vs 7) | - |

Final run: 50 tests (32 pinned, 18 protect), broken 2, encode a bug: pinned 0, protect 1. Rule items: 26 closed, 6 finding, 12 waived, 2 infeasible, 0 open. Targeted debug runs on one or two targets: 5 runs, $0.035. All M4 live LLM spend: about $0.36 (ledger $0.288, of which run 4 kept only $0.009 of its $0.079).

### M5 live runs (docker, standard)

| Run | What | Result | LLM calls | Cost | Wall s |
|---|---|---|---|---|---|
| `20261208-185513-315538` | `snapshot --eval shoplite` on a copy, 6 targets | 6 findings: **confirmed 2, high 4**, medium 0, needs_decision 0 | 333 + 12 cached | $0.0890 | 881 |
| `20261208-192023-dff285` | demo 1, first try (base to N1 fix) | 0 behaviour changes (led to saving the twin as a protect test) | 8 + 4 cached | $0.0009 | 134 |
| `20261208-192633-26e83d` | `tax_cents` snapshot on base, new code | 3 confirmed, 5 tests | 19 + 10 cached | $0.0034 | 127 |
| `20261208-192845-d5e336` | demo 1: N1 fix | **3 behaviour changes, all `intended` (80 to 81), no regression**, suite updated, 0 findings | 25 + 2 cached | $0.0073 | 168 |
| `20261208-193203-f60aec` | demo 2: shipping threshold 5000 to 6000, same task text | **1 `regression`** (shipping 0 to 599), 1 high finding | 13 | $0.0033 | 100 |
| `20261208-193540-cce3fe` | REST API: `/health`, `POST /runs/snapshot`, findings, report (`tax_cents`) | done, 2 confirmed | - | $0.0050 | - |
| `20261208-193755-a7bb2e` | MCP stdio (official SDK client) `verify_snapshot` (`tax_cents`) | 2 confirmed, report path returned | - | $0.0038 | 117 |

All M5 live LLM spend: **$0.113** (ledger $0.6769 to $0.7896; embeddings not counted). The N1 pinned tests from the base snapshot, re-run unchanged in docker, fail on base and pass on the fix.

Score of `20261208-185513-315538` (run before the change that saves the twin as a protect test; the 6-target eval was not repeated after it): **5 of 6 bugs (N1 N2 N3 N5 N6), all by pinned tests**; N4 missed. 51 tests (33 pinned, 18 protect), broken 2, encode a bug: pinned 0, protect 2.

| Findings tier | True | All | Precision |
|---|---|---|---|
| confirmed | 2 | 2 | 100% |
| high | 4 | 4 | 100% |
| all | 6 | 6 | 100% |

Offline: `pytest` 214 passed, `ruff check .` clean (225 after the final review fixes). The MCP check used the SDK's stdio client; the user's Claude Code configuration was not changed (command in `README.md`).

### Final review confirmation run

- 2026-12-08, `snapshot fixtures/shoplite --targets app/services/pricing.py::tax_cents --backend docker`, budget $0.05, run `20261208-210745-57da73`: done, 127 s, 20 LLM calls + 5 cached, **$0.0034**. Workspace lock held during the run (`workspace.lock.json` named the process) and released after; snapshot = the 22 files git keeps; knowledge base not rebuilt (same files), so no embedding calls; ledger `quick_check` ok, no run left `running`/`queued`, no `-wal` left.
- Findings: 2 (N1). As run: `confirmed` (R-48413c-4) and `high` (R-48413c-1). That showed a bug in the new example check: the docs write "1 007 cents" (space-grouped) and it read 1 and 7; it also counted a number found only in a test comment. Fixed (digit groups joined; only test code counts) and re-checked offline on the run's candidates: R-48413c-1 (documented example 1 007 -> 81) is `confirmed`; R-48413c-4 (examples are rounding steps 80.56 -> 81, not the test input) is `high`.
- An idle `python -m testpulse mcp` server (started before the review fixes, old code without the lock) was running during the run; it made no calls. Restart MCP clients to load the new code.

### M2 bug-linking check (card links the bug site with confidence >= 0.5, from the bug's doc section)

First try: 2 of 6 (N1, N3). After the candidate and prompt changes:

| Bug | Site | Doc section | Linked | Rule ids |
|---|---|---|---|---|
| N1 | `app/services/pricing.py::tax_cents` | Pricing > Sales tax | yes | R-48413c-4 |
| N2 | `app/services/pricing.py::price_order` | Coupons > Coupon validity | yes | R-e6ad75-6 |
| N3 | `app/services/inventory.py::reserve_stock` | Stock | yes | R-1b1987-3 |
| N4 | `app/services/cart.py::update_quantity` | Cart | yes | R-6b5c28-4 |
| N5 | `app/routers/auth.py::login` | Accounts | yes | R-1fc216-1 |
| N6 | `app/services/orders.py::transition_order` | Stock | yes | R-1b1987-6 |

(Only the card that states the broken rule is listed; other cards of the section link the site too.)
