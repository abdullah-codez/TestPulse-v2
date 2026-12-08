# M2 — Rule Book + Plan (+ LangGraph workflow skeleton)

**Goal:** turn the docs into rule cards, rank targets by risk, and give each target a checklist
of obligations. Wire the first LangGraph workflow: `prepare → rulebook → plan`. No tests are
generated yet. At the end, `python -m testpulse plan fixtures/shoplite` prints a believable
checklist per target, and its only LLM calls are the Rule Book's.

**Read:** ARCHITECTURE §3 (Rule Book), §4, §12 (LangGraph) · CONTRACTS §3 (`RuleCard`,
`Target`, `Obligation`), §4, §9 (`RuleReaderOut`).

**Not in this milestone:** writing or running tests.

Graph node attributes available from the ported KB (v1 `SymbolNode.to_dict`): `node_type`
(`file`/`class`/`function`/`method`), `label`, `source_file`, `line_start`, `line_end`,
`docstring`, `signature`, `cyclomatic_complexity`, `is_test`, `is_entry_point`, `http_method`,
`full_route_path`, `module_path`, `parent_id`. Call edges: use v1
`queries.behavioural_predecessors/successors`.

---

## Task 1 — Code search by id (Must)

In `kb/tools.py`, add `search_code_ids(query: str, top_k: int = 8) -> list[str]`. It runs the
same Qdrant code-collection query as the existing `search_code` tool, but returns the node ids
from the payload in rank order. Port or keep the bag-of-words embedder for offline tests.

## Task 2 — Rule Book (Must)

`prepare/rulebook.py`:

```python
@dataclass
class DocSection:
    section_hash: str      # sha256 of the normalised text (strip, collapse whitespace)
    location: str          # "docs/business_rules.md > Pricing > Sales tax" (file + breadcrumb)
    text: str

def doc_sections(kb: KnowledgeBase, snapshot_dir: Path) -> list[DocSection]
def build_rulebook(kb, snapshot_dir: Path, router: LLMRouter, settings) -> list[RuleCard]
def load_rulebook(workspace_id: str, settings) -> list[RuleCard]
def cards_for(node_id: str, cards: list[RuleCard], min_conf: float = 0.5) -> list[RuleCard]
```

**`doc_sections`:**
- Use v1's `discover_repo_documents()` and `chunk_document()`. Each doc chunk (a heading
  section, already split when oversized, heading-only sections already skipped) becomes one
  `DocSection`.
- Skip the client's README sections titled install/setup/running/development.
- Skip sections shorter than 80 characters.

**`build_rulebook` algorithm:**

1. Load the cache `.testpulse/rulebook/<workspace_id>/cards.json`
   (`{section_hash: [RuleCard dumps]}`).
2. For each section **not** in the cache, collect its candidates:
   - `search_code_ids(section.text[:1500], top_k=8)`;
   - plus all route handlers.

   Drop test nodes and file nodes. For each candidate, show `node_id`, `signature` and the
   first 3 docstring lines. For routes, prefix the line with `METHOD /path`. **Never send
   function bodies.**
3. Call `router.complete_structured("rule_reader", messages, RuleReaderOut)` for the uncached
   sections, at most 4 in parallel (`concurrent.futures.ThreadPoolExecutor(max_workers=4)`).
4. Validate each `RuleCardDraft`:
   - drop it if `quote` is not a substring of the section text after whitespace normalisation;
   - drop links whose `node_id` was not among the candidates;
   - clamp confidences to 0..1.

   Build each `RuleCard` with `rule_id = f"R-{section_hash[:6]}-{n}"` (n from 1, in output
   order), plus `doc_location` and `section_hash`.
5. Write the cache back with every section's cards, including empty lists, so sections without
   rules are cached too.
6. Return all cards for current sections. Cached sections whose hash no longer exists are
   simply not returned.

**Prompt** `prompts/rule_reader.md`:

```
You extract business rules from one section of an application's documentation.

A business rule is a statement about how the application must behave that a test could check:
a calculation, a limit, a validation, an allowed or forbidden state change, a permission, an
error that must be raised. Background text, setup instructions and descriptions without a
checkable behaviour are NOT rules.

For each rule return:
- quote: the exact sentence(s) from the section that state the rule, copied verbatim.
- statement: the rule restated plainly and precisely (units, rounding, inclusive/exclusive bounds).
- examples: every worked example the section gives for this rule, copied exactly as input/output
  strings. Do not invent examples.
- layer: "service" (business logic functions), "api" (HTTP behaviour: status codes, request
  validation, response shape) or "db" (stored data/constraints).
- links: functions from the CANDIDATES list that implement or enforce this rule, with confidence
  0..1. Use only node_ids from the list. Prefer the function that performs the calculation or
  check itself over functions that merely call it. Leave empty if none fits.

One rule per independent behaviour: "tax is 8%" and "tax rounds half-up" are two rules if a
function could get one right and the other wrong. Return {"rules": []} if the section has no rule.
Return JSON only, matching:
{"rules": [{"quote": str, "statement": str, "examples": [{"input": str, "output": str}],
            "layer": "service"|"api"|"db", "links": [{"node_id": str, "confidence": float}]}]}
```

User part: `SECTION LOCATION:`, `SECTION TEXT:`, `CANDIDATES:` (one per line:
`node_id | METHOD /path (routes only) | signature | docstring first lines`).

## Task 3 — Ranker (Must)

`plan/ranker.py`:

```python
def rank_targets(G: nx.DiGraph, cards: list[RuleCard], hashes: dict[str, str],
                 max_targets: int, explicit: list[str] | None = None) -> list[Target]
```

1. **Candidates:** nodes with `node_type in ("function", "method")` and `not is_test`.
2. **Excluded:**
   - dunder methods (`__x__`);
   - generator dependency providers: the source contains `yield` and the name or source
     mentions `session` or `db`;
   - trivial functions (v1 `is_trivial_function`) **with no direct rule**;
   - private names (`_x`) with no direct rule;
   - functions in `config`, `settings` or `migrations` modules.
3. **Direct rules:** cards linking the node with confidence ≥ 0.5. **Inherited rules:** direct
   rules of the node's direct callees (`behavioural_successors`).
4. **Score:**
   `cyclomatic_complexity × (1 + len(direct) + 0.5 × len(inherited)) × (1 + log2(1 + n_callers))`,
   where `n_callers = len(behavioural_predecessors)`.
5. **Fields:**
   - `scope = "integration"` if `is_entry_point` else `"unit"`;
   - `route = f"{http_method} {full_route_path}"` for entry points;
   - `ast_hash` from `hashes`;
   - `file`, `start_line`, `end_line` from the node.
6. **Order:** sort by score descending, then node id. Return the top `max_targets`.
7. **Explicit targets:** if `explicit` is given, return exactly those nodes in that order
   (still filling the fields), even if excluded. Raise a clear error for unknown ids.

## Task 4 — Obligations (Must)

`plan/obligations.py`:

```python
def build_obligations(target: Target, snapshot_dir: Path, cards: list[RuleCard]) -> list[Obligation]
```

Parse the **whole file** with `ast` and find the `FunctionDef`/`AsyncFunctionDef` whose line
span matches the target, so line numbers are file line numbers. Walk only that function's body,
including nested blocks but not nested function definitions. Number the obligations `O1, O2,
...` in this order: first the structural ones sorted by `(line, kind, side)`, then the rule ones.

| Node | Obligations |
|---|---|
| `ast.If` (includes `elif`, which is an `If` inside `orelse`) | `branch` true + `branch` false, `line = node.lineno`, detail `"if <ast.unparse(test)> (line N): true side"` |
| `ast.While` | same as `If` |
| `ast.Compare` with exactly one comparator, op in `< <= > >= == !=`, one side a numeric `Constant` or a `Name` in UPPER_CASE | one `boundary`, detail `"boundary <unparse> (line N)"` |
| `ast.Raise` whose exception is a `Call` or `Name` | one `raise`, `exception = name` (for `HTTPException(status_code=404, ...)` use `"HTTPException:404"`), detail `"raise <name> (line N)"` |
| each direct card (confidence ≥ 0.5) | one `rule` per example (`example_index` 0..), or one with `example_index=None` if no examples; detail `"<rule_id>: <statement>"` (+ `" — example: <input> → <output>"`) |

Skip `raise` statements without an exception (bare re-raise). Skip comparisons inside
`assert` statements.

## Task 5 — LangGraph workflow skeleton (Must)

`workflow/state.py`: `SnapshotState` and `TargetTask` exactly as CONTRACTS §4.

`workflow/snapshot_graph.py`:

```python
def build_snapshot_graph(checkpointer=None, *, stop_after_plan: bool = False) -> CompiledGraph
def run_plan(repo_path: str, settings, targets: list[str] | None = None) -> SnapshotState
```

Nodes are plain functions `(state) -> dict` (a partial state update):

- `prepare`:
  - `start_run(kind="snapshot")`;
  - create the snapshot under `runs/<run_id>/snapshot`;
  - `sync_knowledge_base`;
  - `build_setup_file`;
  - set `snapshot_dir`, `workspace_id`, `setup_dir`.

  If the setup file is not ok, append to `errors` and route to `END`, using a conditional
  edge that checks `state["errors"]`.
- `rulebook`: `build_rulebook`; set `rule_count`.
- `plan`: `rank_targets` + `build_obligations`; record targets and obligations in the ledger;
  set `targets` and `obligations` (as dumps).

Edges: `START → prepare → rulebook → plan → END` (M3 replaces `plan → END` with the fan-out).

Checkpointer: `SqliteSaver` from `langgraph.checkpoint.sqlite` at `.testpulse/checkpoints.db`.
Check the installed version's API: recent versions use `SqliteSaver.from_conn_string(path)` as a
context manager. Invoke with `config={"configurable": {"thread_id": run_id}}`. Generate the
`run_id` before invoking and pass it in the initial state (`prepare` then uses it instead of
creating a new one).

The KB object, the router and the settings are not stored in the state. Each node rebuilds
what it needs from `repo_path` and `workspace_id` (KB loading is cheap after the first build).

## Task 6 — CLI (Must)

- `python -m testpulse rules <repo_path>`: build or load the Rule Book and print the cards
  grouped by `doc_location`: rule id, statement, examples, links with confidence.
- `python -m testpulse plan <repo_path> [--targets id1,id2] [--max N]`: run the graph with
  `stop_after_plan` and print, for each target, the score, scope and route, then each
  obligation (`O3 boundary  qty > 99 (line 12)`). End with LLM calls and cost.

## Task 7 — Tests (Should)

- `test_obligations.py`: one hand-written function with if/elif/else, a while, a comparison
  against `MAX_QTY`, a comparison of two variables (no obligation), `raise ValueError`,
  `raise HTTPException(status_code=404)`, and a nested function (ignored). Assert the exact
  list of kinds, lines and sides.
- `test_ranker.py`: on the mini_app graph, `get_db` is excluded, a trivial function with a
  linked rule is included, and explicit targets override ranking.
- `test_rulebook.py`, with FakeLLM:
  - a quote not found in the section is dropped;
  - a link to a non-candidate is dropped;
  - the second build makes no LLM call (cache);
  - the rule ids are stable.
- `test_snapshot_graph.py`: the graph runs `prepare → rulebook → plan` on mini_app with
  FakeLLM and the local backend, and the state holds targets and obligations.

## Task 8 — Rule Book check on ShopLite (Should)

Live, one run: for each bug in `evals/shoplite_answer_key.json`, check that some card has a
link to the bug's `site` with confidence ≥ 0.5, and that its `doc_location` contains the bug's
`doc`. Print a table (bug, linked yes/no, rule_id) and copy it into PROGRESS. If a bug is not
linked, improve the prompt once. If it is still missing, record it as a known gap.

---

## Acceptance checklist

- [ ] `pytest` and `ruff check .` pass offline.
- [ ] `python -m testpulse rules fixtures/shoplite` (live) produces cards for the doc sections
      of all 6 seeded bugs, or the misses are listed in PROGRESS. A second run makes zero
      `rule_reader` calls.
- [ ] `python -m testpulse plan fixtures/shoplite` excludes `get_db`, ranks the bug sites and
      rule-heavy services near the top, and shows branch/boundary/raise/rule obligations with
      correct file line numbers.
- [ ] Planning makes no LLM calls except the Rule Book's (check `llm_calls` roles).
- [ ] The run appears in `checkpoints.db` under its `run_id`.

## Pitfalls

- Keep the oracle rule in mind: rule cards will be shown to the oracle later, so the
  statement must come from the doc, not from the code. The rule reader never sees bodies.
- ShopLite has tables (loyalty tiers) and lists (coupon validity). A table can become one card
  with several examples, or one card per row; both are fine.
