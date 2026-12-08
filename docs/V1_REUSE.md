# What to take from v1

v1: https://github.com/abdullah-codez/TestPulse (commit `e67bae1`). Clone it once, shallow, next
to this repo, as a read-only reference:

```bash
git clone --depth 1 https://github.com/abdullah-codez/TestPulse ../testpulse-v1
```

Read only the files you need for the current task. Do not import from `../testpulse-v1`; copy
into this repo and adapt. Keep v1's tests for ported modules where they still apply.

## Port (copy, adapt imports/config, keep behaviour)

| v1 path | v2 path | Notes |
|---|---|---|
| `src/testpulse/graph/*` | `src/testpulse/kb/graph/` | Tree-sitter graph, AST body hashes, cross-file resolver, entry points (route detection), queries, diff/blast radius. Python is the only language needed; leave JS/TS code in place if removing it is risky. Skip `reporter.py` HTML unless trivial. |
| `src/testpulse/rag/*` | `src/testpulse/kb/rag/` | Chunker (with the "no heading-only chunks" fix), Jina embedder, Qdrant indexer (lazy open/close, hash skip), retriever with multi-query Pipeline B. |
| `src/testpulse/core/knowledge_base.py` | `src/testpulse/kb/knowledge_base.py` | `KnowledgeBase.build()`, `compute_workspace_id`. |
| `src/testpulse/pipeline/code_facts.py` | `src/testpulse/kb/code_facts.py` | Module constants, type context, `derive_test_harness()` (feeds the setup file). |
| `src/testpulse/pipeline/planner_tools.py` | `src/testpulse/kb/tools.py` | Read-only toolbox for the Writer; keep the guardrails (caps, untrusted-data wrapping, cache). |
| `src/testpulse/llm/router.py` | `src/testpulse/llm/router.py` | Keep failover, backoff, JSON fence cleaning, Pydantic parsing, tool-message handling. Replace tiers with roles; add cache + ledger logging + registry. |
| `src/testpulse/sandbox/results.py` | `src/testpulse/sandbox/results.py` | JUnit parsing and failure kinds, first project frame. |
| `src/testpulse/sandbox/runner.py` | `src/testpulse/sandbox/runner.py` | Keep isolation flags, `create_snapshot()`, no silent fallback, minimal env. Change from one container per test run to a warm container (CONTRACTS §7). |
| `src/testpulse/pipeline/validator.py` → `detect_ast_smells`, `generate_logic_mutants` | `generate/checks.py`, `generate/mutants.py` | Stdlib `ast` smell rules (not Tree-sitter: it crashed on generated code); extend both per ARCHITECTURE. |
| `src/testpulse/core/config.py` | `src/testpulse/config.py` | Pattern only (pydantic-settings, path resolution, digit separators). New keys per CONTRACTS §4. |
| `docker/Dockerfile.sandbox-python` | `docker/Dockerfile.sandbox` | See M1 Task 5 for the package list. |
| `tests/fixtures/ecommerce_app/` | `fixtures/shoplite/` | ShopLite benchmark app with 6 seeded bugs (N1–N6). Copy as is. |
| `evals/ecommerce_app/answer_key.json` | `evals/shoplite_answer_key.json` | Ground truth: routes, bugs with buggy/fixed patches, targets. Never feed it to any prompt. |
| `evals/c1_writer_eval.py` (`make_workspace`, variant scoring) | `evals/score.py` (M4) | Keep the scoring rule: a test catches bug k iff it fails on the buggy app and passes when only k is fixed. |

## Read for background only (do not port)

- `OVERVIEW.md`, `AGENTS.md`: v1's goals and laws. v2's rules are in `CLAUDE.md`.
- `IMPLEMENTATION_LOG.md` Milestones 3.3–3.5: what failed and why (B4 root cause, DeepSeek
  reasoning-token truncation, Tree-sitter crash on generated code).

## Do not port

`pipeline/orchestrator.py`, `pipeline/planner.py`, `pipeline/writer.py`,
`pipeline/context_gatherer.py`, `pipeline/external_validator.py`, the rest of
`pipeline/validator.py`, `api/`, `models/database.py`. Their design is replaced. v2 still uses
FastAPI, SQLAlchemy and LangGraph, with new code (see the milestone files). Ideas worth keeping
from the old modules are already in ARCHITECTURE.md.

## Known v1 lessons

- DeepSeek with reasoning on spent 15k of 16k output tokens thinking → truncated JSON. Keep
  reasoning off for the Writer; give reasoning roles a generous output cap.
- Heading-only doc chunks crowded out real rules. Keep the chunker fix.
- `get_db` ranked as a top unit target. Exclude dependency providers in the ranker.
- Tree-sitter (py-tree-sitter 0.26, CPython 3.14) crashed natively on some generated test
  files. Use stdlib `ast` for anything that parses generated tests. Prefer Python 3.12 for the
  host venv.
