# Progress

Update at the end of every session. Keep each entry short: what is done, what is not, why.

## Status

| Milestone | Status | Session date |
|---|---|---|
| M1 Foundations + Prepare | **done** | 2026-12-08 |
| M2 Rule Book + Plan | not started | |
| M3 Protect tests | not started | |
| M4 Bug-hunting (pass-then-pin) + eval | not started | |
| M5 Evidence ladder, report, MCP, verify_change | not started | |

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
- M1: `TESTPULSE_PROFILE` is the field `default_profile`, because `Settings.profile()` is a method.

## Known gaps

<!-- One line each: what is missing or weak, and where it should be handled. -->

- The smoke test does not call `auth_headers` (spot-checked by hand on ShopLite in Docker). M3.
- LLM answers are cached, so re-running a failed `prepare` replays them; set `TESTPULSE_LLM_CACHE=false` to retry.
- Coverage collection and mutants are `NotImplementedError` stubs. M3.
- `.env` and `.testpulse/` are resolved from the current directory; matters when MCP starts elsewhere. M5.
- Embedding calls are not recorded in the ledger, so run cost excludes them. M5 report.
- Run snapshots under `.testpulse/runs/` are never pruned.

## Live run numbers

<!-- Per live run: date, milestone, targets, LLM calls, cost, wall time, key result. -->

- 2026-12-08, M1, `prepare fixtures/shoplite --backend local`: 118 nodes, 251 edges, 17/17 routes; 1 `setup_writer` call (2778 in / 9833 out tokens, 48 s, $0.013 at peak list price); `tp_setup.py` accepted first try. Second run: 0 files reindexed, 0 LLM calls.
- 2026-12-08, M1, same `tp_setup.py` on **docker**: smoke test 2/2 passed. Backends verified: local and docker.
- 2026-12-08, M1 review, docker: `tp_setup.py` accepted first try on legacy_app (2 models, app factory, $0.004) and sqlmodel_app (2 models, $0.002); ShopLite rebuilt with the new prompt ($0.008).
