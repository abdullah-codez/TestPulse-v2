"""Pass-then-pin on mini_app with a scripted Writer and oracle and the local sandbox."""

from __future__ import annotations

import json

import pytest
from test_protect_pipeline import NODE, _module, make_job  # noqa: F401  (fixture)

from testpulse.config import settings
from testpulse.generate.protect import contribution_filter
from testpulse.hunt.pin import hunt_rules
from testpulse.llm.fake import FakeLLM
from testpulse.models import Obligation, RuleCard

TOTAL = RuleCard(rule_id="R-t-1", quote="price times quantity", layer="service",
                 statement="The line total is the unit price times the quantity.",
                 doc_location="Line total", section_hash="s")


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_cache", False)


def _oracle(expected, applicable: bool = True) -> str:
    return json.dumps({"applicable": applicable, "expected": expected, "derivation": "by the rule",
                       "from_example": False,
                       "reason_if_not_applicable": None if applicable else "wrong layer"})


def _twin(quantity: int) -> str:
    return _module(f"def test_total_{quantity}():\n    observe(order_total(250, {quantity}))\n")


def _job(build, fake: FakeLLM, count: int):
    job = build(fake)
    job.cards = [TOTAL]
    job.obligations = {f"O{n}": Obligation(id=f"O{n}", target=NODE, kind="rule", rule_id="R-t-1",
                                           detail="total") for n in range(1, count + 1)}
    return job


def test_finding_closed_and_waived(make_job) -> None:  # noqa: F811
    fake = FakeLLM({"writer": [_twin(4), _twin(3), _twin(2)],
                    "oracle": [_oracle(1200), _oracle(1200), _oracle(1100), _oracle(750),
                               _oracle(None, applicable=False)]})
    job = _job(make_job, fake, 3)
    hunt_rules(job)

    assert [o.status for o in job.obligations.values()] == ["finding", "closed", "waived"]
    candidate = job.candidates[0]
    assert (candidate.expected_repr, candidate.observed_repr) == ("1200", "1000")
    assert candidate.oracle_samples == ["1200", "1100"]  # asked only after the failure
    assert "assert order_total(250, 4) == 1200" in candidate.test.source
    # today's value at the disputed inputs is protected too; the pinned test itself is not kept
    assert job.kept == ["test_total_4_2", "test_total_3"]
    assert "assert order_total(250, 4) == 1000" in job.tests["test_total_4_2"].source
    assert not job.tests["test_total_4_2"].pinned
    assert job.obligations["O3"].reason == "wrong layer"

    contribution_filter(job)
    assert job.kept == ["test_total_4_2", "test_total_3"]
    assert job.obligations["O2"].status == "closed"


def test_a_twin_gets_one_fix_round_then_the_item_is_infeasible(make_job) -> None:  # noqa: F811
    rejected = _module("def test_rejects():\n    observe(order_total(250, 11))\n")
    outcome = _module("""
def test_rejects():
    def _outcome(fn):
        try:
            fn()
            return "accepted"
        except Exception:
            return "rejected"
    observe(_outcome(lambda: order_total(250, 11)))
""")
    fake = FakeLLM({"writer": [rejected, outcome, rejected, rejected],
                    "oracle": [_oracle("rejected")]})
    job = _job(make_job, fake, 2)
    hunt_rules(job)
    assert [o.status for o in job.obligations.values()] == ["closed", "infeasible"]
    assert "the target raised" in job.obligations["O2"].reason
    assert "the target raised" in fake.calls[1]["messages"][1]["content"]


def test_a_route_that_crashes_answers_500_in_a_rule_check(make_job) -> None:  # noqa: F811
    job = make_job(FakeLLM({}))
    source = ("import pytest\nfrom app.main import app\n\n\n"
              "@app.get('/boom')\ndef boom():\n    raise RuntimeError('x')\n\n\n"
              "@pytest.mark.tp_bug_hunt\ndef test_rule(client):\n"
              "    assert client.get('/boom').status_code == 500\n\n\n"
              "def test_protect(client):\n"
              "    with pytest.raises(RuntimeError):\n        client.get('/boom')\n")
    result = job.runner.run_tests({"test_boom.py": source})
    assert [o.outcome for o in result.outcomes] == ["passed", "passed"], result.log_tail
