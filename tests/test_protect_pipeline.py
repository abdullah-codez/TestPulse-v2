"""The protect pipeline on mini_app with a scripted Writer and the local sandbox."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from test_setup_file import VALID_SETUP

from testpulse.config import settings
from testpulse.generate.job import TargetJob
from testpulse.generate.mutants import mutation_score
from testpulse.generate.protect import contribution_filter, process_new_tests, protect_target
from testpulse.generate.suite_store import load_suite, save_suite
from testpulse.generate.writer import build_context, parse_module
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import Budget, BudgetExceeded, LLMRouter, extract_code
from testpulse.plan.obligations import build_obligations
from testpulse.plan.ranker import rank_targets
from testpulse.prepare.setup_file import support_files
from testpulse.prepare.snapshot import create_snapshot, sync_knowledge_base
from testpulse.sandbox.runner import LocalSandbox

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"
NODE = "app/logic.py::order_total"
EQUIVALENT_NO = '{"equivalent": false, "reason": "differs"}'


def _embed(texts: list[str]) -> list[list[float]]:
    return [[1.0] * 32 for _ in texts]


def _module(body: str) -> str:
    return ("```python\nimport pytest\nfrom app.logic import order_total\n"
            f"from tp_helpers import observe\n\n{body}\n```")


@pytest.fixture
def make_job(tmp_path: Path):
    snapshot = create_snapshot(MINI_APP, tmp_path / "snapshot")
    kb = sync_knowledge_base(MINI_APP, settings, embedder_fn=_embed)
    tp_setup = extract_code(VALID_SETUP)
    runner = LocalSandbox()
    runner.start(snapshot, support_files(tp_setup))

    def build(fake: FakeLLM, budget: float = 5.0) -> TargetJob:
        target = rank_targets(kb.graph, [], kb.hashes, 1, [NODE], source_root=snapshot)[0]
        items = build_obligations(target, snapshot, [])
        return TargetJob(
            target=target, obligations={o.id: o for o in items}, cards=[],
            profile=settings.profile("standard"), settings=settings,
            router=LLMRouter(settings, run_id="r1", completion_fn=fake, budget=Budget(budget)),
            runner=runner, kb=kb, snapshot_dir=snapshot, work_dir=tmp_path / "work",
            file_source=(snapshot / target.file).read_text(encoding="utf-8"), tp_setup=tp_setup,
            deadline_ts=time.time() + 600)

    yield build
    runner.stop()


def test_context_blocks_are_in_order(make_job) -> None:
    context = build_context(make_job(FakeLLM({})))
    headers = [line for line in context.splitlines() if line.startswith("## ")]
    assert headers == ["## Setup helpers", "## Rules for this module", "## Target",
                       "## Functions it calls", "## How callers use it",
                       "## Constants and classes"]
    assert "fixture db_session" in context and "def make_item(db, **overrides)" in context
    assert "# defaults: 'name': 'widget', 'price_cents': 100, 'stock': 5" in context
    assert "import: from app.logic import order_total" in context
    assert "   6|     if quantity > MAX_QUANTITY:" in context and "MAX_QUANTITY = 10" in context


def test_fix_round_flaky_drop_and_duplicate_filter(make_job, tmp_path: Path) -> None:
    counter = (tmp_path / "counter.txt").as_posix()
    draft = _module(f"""
def test_total():
    observe(order_total(100, 2))


def test_total_again():
    observe(order_total(100, 2))


def test_typo(db_sesion):
    observe(order_total(100, 3))


def test_flaky():
    from pathlib import Path
    path = Path({counter!r})
    n = int(path.read_text()) if path.exists() else 0
    path.write_text(str(n + 1))
    observe(order_total(1, 1) + n)


def test_vague():
    order_total(1, 1)
""")
    check_fix = _module("def test_vague():\n    order_total(1, 1)\n")  # still no assertion
    setup_fix = _module("def test_typo(db_session):\n    observe(order_total(100, 3))\n")
    fake = FakeLLM({"writer": [check_fix, setup_fix]})
    job = make_job(fake)
    _, tests = parse_module(extract_code(draft), NODE)

    accepted = process_new_tests(job, tests, "draft")
    assert accepted == ["test_total", "test_total_again", "test_typo"]
    assert "assert order_total(100, 2) == 200" in job.tests["test_total"].source
    assert any("dropped test_flaky: flaky" in n for n in job.notes)
    assert any("dropped test_vague: no assertion" in n for n in job.notes)
    assert "db_sesion" in fake.calls[1]["messages"][1]["content"]

    contribution_filter(job)
    assert job.kept == ["test_total"]


def test_protect_target_kills_the_survivor_in_the_mutant_round(make_job) -> None:
    draft = _module("""
def test_small():
    observe(order_total(100, 2))


@pytest.mark.obligations("O4")
def test_too_many():
    with pytest.raises(ValueError):
        order_total(100, 20)
""")
    boundary = _module("def test_at_limit():\n    observe(order_total(100, 10))\n")
    fake = FakeLLM({"writer": [draft, boundary], "equiv_judge": [EQUIVALENT_NO]})
    job = make_job(fake)
    protect_target(job)

    structural = {o.id: o.status for o in job.obligations.values() if o.kind != "rule"}
    assert structural == {"O1": "closed", "O2": "closed", "O3": "closed", "O4": "closed"}
    assert sorted(job.kept) == ["test_at_limit", "test_small", "test_too_many"]
    assert mutation_score(job.mutants) == 1.0
    assert "x" not in job.kept and "quantity >= MAX_QUANTITY" in fake.calls[-1]["messages"][1]["content"]

    path = save_suite(job, "ws1", "r1")
    source, entry = load_suite("ws1", NODE)
    assert path.name == "app_logic_py__order_total.py" and entry["ast_hash"] == job.target.ast_hash
    result = job.runner.run_tests({"test_saved.py": source})
    assert [o.outcome for o in result.outcomes] == ["passed"] * 3


def test_an_exhausted_budget_keeps_what_is_ready(make_job) -> None:
    draft = _module("""
def test_small():
    observe(order_total(100, 2))


def test_broken(db_sesion):
    observe(order_total(100, 3))
""")
    job = make_job(FakeLLM({}))
    job.router.budget.limit_usd = 0.0  # the fix round cannot be paid for
    _, tests = parse_module(extract_code(draft), NODE)
    with pytest.raises(BudgetExceeded):
        process_new_tests(job, tests, "draft")
    assert job.kept == ["test_small"]


def test_draft_call_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped connection on the first Writer call does not cost the whole target."""
    from types import SimpleNamespace

    from testpulse.generate import protect
    from testpulse.llm.router import LLMError

    calls: list[str] = []

    def flaky(job, mode, text):
        calls.append(mode)
        if len(calls) == 1:
            raise LLMError("connection reset")
        return ["drafted"]

    monkeypatch.setattr(protect, "write_tests", flaky)
    job = SimpleNamespace(notes=[])
    assert protect._draft(job, "items") == ["drafted"]
    assert calls == ["draft", "draft"] and "draft call 1 failed" in job.notes[0]

    monkeypatch.setattr(protect, "write_tests",
                        lambda *a: (_ for _ in ()).throw(LLMError("down")))
    assert protect._draft(SimpleNamespace(notes=[]), "items") == []


def test_kills_count_only_for_saved_tests() -> None:
    from types import SimpleNamespace

    from testpulse.generate.protect import _kills_by_kept
    from testpulse.models import Mutant

    def mutant(n: str, killers: list[str]) -> Mutant:
        return Mutant(id=n, line=1, col=0, end_line=1, end_col=1, operator="ROR",
                      original="a < b", mutated="a <= b", status="killed", killed_by=killers)

    job = SimpleNamespace(kept=["test_a"], notes=[],
                          mutants=[mutant("M1", ["test_a", "test_b"]), mutant("M2", ["test_b"])])
    _kills_by_kept(job)
    assert job.mutants[0].status == "killed" and job.mutants[0].killed_by == ["test_a"]
    assert job.mutants[1].status == "survived" and job.mutants[1].killed_by == []
    assert mutation_score(job.mutants) == 0.5


def test_draft_without_a_readable_test_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from testpulse.generate import protect

    texts: list[str] = []

    def unparsable_first(job, mode, text):
        texts.append(text)
        return [] if len(texts) == 1 else ["drafted"]

    monkeypatch.setattr(protect, "write_tests", unparsable_first)
    assert protect._draft(SimpleNamespace(notes=[]), "items") == ["drafted"]
    assert texts[0] == "items" and texts[1] != texts[0]  # a cached bad reply is not replayed
