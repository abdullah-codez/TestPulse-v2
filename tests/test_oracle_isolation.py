"""CLAUDE.md rule 5: the oracle never sees function bodies or observed values."""

from __future__ import annotations

import dataclasses
import inspect
from types import SimpleNamespace

from testpulse.hunt.oracle import OracleInput, build_oracle_messages, oracle_input_for
from testpulse.models import GeneratedTest, RuleCard

SOURCE = '''def tax_cents(taxable_cents: int) -> int:
    """Sales tax in cents."""
    # BODY_MARKER_7f3
    return "BODY_MARKER_7f3" and 987654
'''


def test_oracle_input_has_exactly_the_four_allowed_fields() -> None:
    assert [f.name for f in dataclasses.fields(OracleInput)] == [
        "rule", "masked_test", "signature", "docstring"]
    assert list(inspect.signature(build_oracle_messages).parameters) == ["inp"]


def test_neither_the_body_nor_the_observed_value_reaches_the_prompt() -> None:
    rule = RuleCard(rule_id="R-1", quote="Tax is 8%.", statement="Tax is 8%.", layer="service",
                    doc_location="Tax", section_hash="s")
    twin = GeneratedTest(
        name="test_returns_987654", target="p.py::tax_cents", kind="bug_hunt", rule_id="R-1",
        observed=["987654"], imports=["from p import tax_cents"],
        source="@pytest.mark.tp_bug_hunt\ndef test_returns_987654():\n"
               '    """BODY_MARKER_7f3: gives 987654"""\n'
               "    # today it returns 987654\n"
               "    observe(tax_cents(1007))")
    job = SimpleNamespace(
        file_source=SOURCE, cards=[rule],
        target=SimpleNamespace(node_id="p.py::tax_cents", start_line=1, file="p.py"))
    inp = oracle_input_for(job, twin)
    text = "\n".join(m["content"] for m in build_oracle_messages(inp))
    assert "BODY_MARKER_7f3" not in text and "987654" not in text
    assert "def tax_cents(taxable_cents: int) -> int" in text and "Sales tax in cents." in text
    assert "observe(<VALUE TO PREDICT>)  # the value of: tax_cents(1007)" in text
