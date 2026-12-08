"""The blind oracle: the expected value from the documented rule, never from the code."""

from __future__ import annotations

import ast
import copy
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from testpulse.generate.job import TargetJob, function_node
from testpulse.generate.observe import mask_observe
from testpulse.llm.prompts import render
from testpulse.llm.router import LLMRouter
from testpulse.models import GeneratedTest, RuleCard


class OracleOut(BaseModel):
    applicable: bool
    expected: Any = None
    derivation: str
    from_example: bool = False
    reason_if_not_applicable: str | None = None


@dataclass(frozen=True)
class OracleInput:  # the ONLY things the oracle may see
    rule: RuleCard
    masked_test: str
    signature: str
    docstring: str | None


def blind_signature(function: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The signature with every default value shown as `...`: a default is a value from the
    implementation (`threshold=6000`), which the oracle must not see."""
    args = copy.deepcopy(function.args)
    args.defaults = [ast.Constant(value=...) for _ in args.defaults]
    args.kw_defaults = [None if d is None else ast.Constant(value=...) for d in args.kw_defaults]
    returns = f" -> {ast.unparse(function.returns)}" if function.returns else ""
    keyword = "async def" if isinstance(function, ast.AsyncFunctionDef) else "def"
    return f"{keyword} {function.name}({ast.unparse(args)}){returns}"


def oracle_input_for(job: TargetJob, twin: GeneratedTest) -> OracleInput:
    function = function_node(job)
    signature = blind_signature(function)
    rule = next(c for c in job.cards if c.rule_id == twin.rule_id)
    return OracleInput(rule=rule, masked_test=mask_observe(twin), signature=signature,
                       docstring=ast.get_docstring(function))


def build_oracle_messages(inp: OracleInput) -> list[dict]:
    rule = inp.rule
    examples = "\n".join(f"{e.input} -> {e.output}" for e in rule.examples) or "(none)"
    user = "\n\n".join([
        f"RULE {rule.rule_id} ({rule.doc_location})",
        f"QUOTE:\n{rule.quote}",
        f"STATEMENT:\n{rule.statement}",
        f"EXAMPLES:\n{examples}",
        f"TARGET SIGNATURE:\n{inp.signature}",
        f"TARGET DOCSTRING:\n{inp.docstring or '(none)'}",
        f"TEST:\n{inp.masked_test}",
    ])
    return [{"role": "system", "content": render("oracle")}, {"role": "user", "content": user}]


def ask_oracle(router: LLMRouter, inp: OracleInput, sample: int | None = None) -> OracleOut:
    messages = build_oracle_messages(inp)
    if sample:  # a different request, so the cache does not replay the first answer
        messages[-1]["content"] += f"\n\nSample {sample}"
    return router.complete_structured("oracle", messages, OracleOut)
