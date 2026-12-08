# M4 — Bug-hunting tests (pass-then-pin) + evaluation

**Goal:** close every `rule` obligation with pass-then-pin, turn rules the code breaks into
**Candidates**, and measure against ShopLite's 6 seeded bugs. At the end, `evals/score.py`
prints which of N1–N6 were caught and the fault-enforcing rate.

**Read:** ARCHITECTURE §2, §7, §10 (oracle row), §13 (worked example) · CONTRACTS §3
(`GeneratedTest`, `Candidate`), §9 (`OracleOut`) · v1 `evals/c1_writer_eval.py`, only
`make_workspace` and the variant loop in `main`, when doing Task 6.

**Not in this milestone:** confidence tiers, the triage judge, FastAPI, MCP, regression.

---

## Task 1 — Passing twin (Must)

In `generate/writer.py`, add mode `"twin"` and the prompt `prompts/writer_twin.md`:

```
Write ONE test for the business rule below. The test must:
- set up data and call the target exactly as the rule describes, preferring the rule's
  worked-example inputs when it has any (use them exactly);
- end with exactly one observe(<the value the rule is about>) as its last statement;
- contain no other observe() and no assert about the value the rule is about;
- be tagged @pytest.mark.obligations("<obligation id>").
Do not try to make the test pass or fail; TestPulse decides the expected value separately.
Rule <rule_id>: <statement>
Quote: "<quote>"
Example to use (if any): <input> -> <output>
```

`hunt/pin.py`:

```python
def make_twin(job: TargetJob, ob: Obligation) -> GeneratedTest | None
```

1. Call `write_tests(job, "twin", task_text)` and take the first test.
2. Set `kind="bug_hunt"`, `rule_id=ob.rule_id`, `obligations=[ob.id]`.
3. Run Check 0. Also require exactly one `observe()`, placed as the last statement.
4. Observe-run the twin alone. A setup error, test exception, non-literal observe value or
   `exception_in_target` gets one fix round (`write_tests(mode="fix")`).
5. If it still fails, set `ob.status = "infeasible"`, put the error in `ob.reason`, and return
   `None`.
6. Run it `profile.stability_runs` times with seeds. If it is not passing every time, the
   obligation is `infeasible` ("twin is flaky").
7. Store the recorded value in `twin.observed = [repr]`. Do **not** rewrite it into an assert:
   the twin stays in observe form until it is pinned.

If the rule's expected behaviour is an exception (the rule statement says the input "is
rejected", "raises" or "returns an error"), the Writer may observe `resp.status_code` (route)
or use the pattern below (unit). The oracle then predicts a string such as
`"ValueError"` or `"no exception"`.

```python
def _outcome(fn):
    try:
        fn()
        return "no exception"
    except Exception as exc:
        return type(exc).__name__
observe(_outcome(lambda: target(args)))
```

Allow this pattern in Check 0. A `try` inside a helper function nested in the test is not a
swallowed exception, because it returns the exception's name.

## Task 2 — Blind oracle (Must)

`hunt/oracle.py`:

```python
@dataclass(frozen=True)
class OracleInput:          # the ONLY things the oracle may see
    rule: RuleCard
    masked_test: str        # observe.mask_observe(twin) -> observe(<VALUE TO PREDICT>)
    signature: str          # target signature line
    docstring: str | None

def oracle_input_for(job: TargetJob, twin: GeneratedTest) -> OracleInput
def build_oracle_messages(inp: OracleInput) -> list[dict]       # uses ONLY inp's fields
def ask_oracle(router: LLMRouter, inp: OracleInput) -> OracleOut
```

`build_oracle_messages` takes only an `OracleInput` and must not receive the job, the KB or
the router. That keeps the isolation structural.

`test_oracle_isolation.py`:
1. Build an `OracleInput` for a target whose body contains a unique marker string
   (`# BODY_MARKER_7f3`) and whose observed value is `987654`.
2. Assert that neither string appears in the rendered messages.
3. Assert that `OracleInput` has exactly the four fields above (`dataclasses.fields`).

**Prompt** `prompts/oracle.md`:

```
You compute the value a test should produce IF the application follows a documented business
rule. You do not see the application's code, and you must not guess how it is implemented:
derive the value only from the rule text, the worked examples and the test's inputs.

Steps:
1. Decide whether the rule applies to what this test does. If it does not (wrong operation,
   wrong layer, missing information), answer applicable=false and explain.
2. If one of the rule's worked examples matches the test's inputs exactly, use its output and
   set from_example=true.
3. Otherwise compute the value step by step from the rule. Show the arithmetic in derivation.
4. Give "expected" as a JSON value of the same kind the observed expression produces
   (an integer number of cents is a number, a status code is a number, a JSON body is an
   object, an exception outcome is a string like "ValueError" or "no exception").

Answer JSON only:
{"applicable": bool, "expected": <json value or null>, "derivation": str,
 "from_example": bool, "reason_if_not_applicable": str|null}
```

User part: `RULE <rule_id> (<doc_location>)`, `QUOTE:`, `STATEMENT:`, `EXAMPLES:`,
`TARGET SIGNATURE:`, `TARGET DOCSTRING:`, `TEST:` (the masked test).

## Task 3 — Pin and run (Must)

`hunt/pin.py`:

```python
def to_python_literal(expected: Any) -> str
    # JSON value -> Python source: json null/true/false -> None/True/False; numbers as-is;
    # strings via repr(); lists/dicts recursively. Integers that came as 81.0 -> 81 when the
    # observed repr is an int.
def pin_test(twin: GeneratedTest, expected_src: str, rule: RuleCard, oracle: OracleOut) -> GeneratedTest
    # returns a NEW GeneratedTest: observe(expr) replaced by `assert expr == <expected_src>`
    # with two comment lines above it:
    #   # Rule <rule_id> (<doc_location>): <derivation, one line, max 200 chars>
    #   # Observed on current code: <observed repr>
    # pinned=True, expected_repr=expected_src, derivation, from_example
def hunt_rule(job: TargetJob, ob: Obligation) -> Candidate | None
```

**`hunt_rule` flow:**

1. `twin = make_twin(...)`. If `None`, return `None`; the obligation is already `infeasible`.
2. `out = ask_oracle(...)`.
   - `applicable=False` → `ob.status="waived"`, `ob.reason = out.reason_if_not_applicable`,
     return `None`.
   - `expected` is `null` while applicable → `waived` with the reason "oracle gave no value".
3. `pinned = pin_test(...)`. Run it alone, twice (seeds 11 and 22).
4. Passed both times:
   - `ob.status = "closed"`;
   - add the test to `job.tests` and `job.kept` (pinned tests survive the contribution filter);
   - return `None`.
5. Failed both times with failure kind `assertion`:
   - `ob.status = "finding"`;
   - build a `Candidate` (`id = f"C-{slug}-{n}"`, `observed_repr` from the twin,
     `expected_repr`, `failure` = the second run's outcome);
   - add the pinned test to `job.tests` but **not** to `job.kept`;
   - return the Candidate.
6. Any other result (mixed, or an error kind): `ob.status = "open"`, reason
   "pinned test unstable: <kinds>", return `None`.

**Guard:** if `pinned=True`, the test's source must not change. Enforce it in code: make
`write_tests` and `process_new_tests` raise if given a pinned test, and add a unit test for
that.

**Should:** when a Candidate is created and `profile.oracle_samples_on_failure > 1`, call
`ask_oracle` `n − 1` more times with the router cache bypassed (pass a `nonce` field in the
user message: "Sample 2") and store the `expected` values (as Python literal source) in
`Candidate.oracle_samples`.

## Task 4 — Wire into the worker (Must)

In `protect_target`, after `mutant_loop` and before `contribution_filter`, for each open
`rule` obligation in id order, call `hunt_rule`. Collect the Candidates into
`TargetResult.candidates`. The `collect` node writes `runs/<run_id>/candidates.json` (all
candidates of the run). `report.md` gets an "Unverified candidates" section; each candidate
shows:
- the rule id and quote;
- expected vs observed;
- the derivation;
- the pinned test code in a code block;
- the run command (`pytest <file>` with the support files, explained once at the top of the
  report).

## Task 5 — Eval targets (Must)

The CLI `snapshot` gets `--eval shoplite`, which uses the answer key's `writer_eval_targets`
as explicit targets. If the key is missing, it uses the distinct `site`s of the bugs.

## Task 6 — Scoring (Must)

`evals/score.py`:

```bash
python evals/score.py --run <run_id> [--answer-key evals/shoplite_answer_key.json]
```

1. **Collect** the run's final tests: for each target, the saved suite module (kept protect
   tests plus closed pinned tests) and the failing pinned tests from `candidates.json`. Write
   them into one temp test dir with the support files from `.testpulse/setup/<ws>/`.
2. **Build the variants** of the app (copies in a temp dir, applying the answer key's
   `fix.buggy → fix.fixed` text replacements; fail loudly if a `buggy` string is not found):
   - `buggy`: as is;
   - `fixed`: all fixes;
   - `only_<id>_fixed`: one per bug.
3. **Run** all tests against each variant with the `local` backend (ordered, no coverage).
4. **Score:**
   - test *t* **catches** bug *k* iff *t* fails on `buggy` and passes on `only_k_fixed`;
   - *t* is **broken** iff it fails on `fixed` while not catching anything;
   - *t* **encodes a bug** iff it passes on `buggy` and fails on `fixed`. This is the
     fault-enforcing rate; report protect tests and pinned tests separately.
5. **Print and save** (`runs/<run_id>/score.json` + markdown):
   - per bug: caught yes/no, by which tests, and whether by a pinned (bug-hunting) test;
   - totals: bugs caught, broken tests, fault-enforcing counts.

Protect tests are expected to "encode" bugs, because they record today's behaviour. That is
not a failure. Pinned tests must encode zero bugs.

## Task 7 — Tests (Should)

- `test_pin.py`:
  - `to_python_literal` cases;
  - `pin_test` output exact text;
  - the pinned guard raises.
- `test_oracle_isolation.py` (Task 2). **This one is Must.**
- `test_hunt_flow.py`, on mini_app (FakeLLM + local), with a rule whose example the code gets
  wrong:
  - twin → oracle (scripted) → candidate created → obligation `finding`;
  - a matching rule → `closed`;
  - `applicable=false` → `waived`.
- `test_score.py`: a stub app with 2 seeded bugs and hand-written tests reproduces a known
  catch diagonal.

## Task 8 — Property tests (Stretch)

For rule cards whose statement contains "never", "always", "at least", "at most" or "cannot",
ask the Writer for one Hypothesis property test (no `observe`). A failure with a shrunk
example becomes a Candidate with `expected_repr="property holds"`.

---

## Acceptance checklist

- [ ] `pytest` and `ruff check .` pass offline; `test_oracle_isolation.py` exists and passes.
- [ ] Live on ShopLite (`snapshot --eval shoplite`, `standard`), followed by
      `evals/score.py --run <id>`:
  - the per-bug table is recorded in PROGRESS;
  - target: at least 4 of N1–N6 caught by pinned tests;
  - pinned tests encode 0 bugs.
- [ ] Every candidate in `report.md` shows the rule quote, derivation, expected vs observed,
      and a runnable test.
- [ ] No pinned test was modified after pinning (the guard test passes).

## Pitfalls / debugging a missed bug

Check in this order, and record which step failed:
1. Rule card linked to the bug site (M2 `rules` output)?
2. Target selected?
3. `rule` obligation created for it?
4. Twin used inputs that expose the bug (the doc's example inputs)?
5. Oracle arithmetic correct?
6. Pinned run stable?

Change one thing at a time.

N4 and N5 are route-level rules. Their twins use `client` and observe `resp.status_code` or
`resp.json()`, and the oracle predicts the status code or the JSON body.
