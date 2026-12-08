from __future__ import annotations

import pytest
from pydantic import BaseModel

from testpulse import ledger
from testpulse.config import settings
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import Budget, BudgetExceeded, LLMAuthError, LLMRouter

MESSAGES = [{"role": "user", "content": "hello, reply in json"}]


class Answer(BaseModel):
    value: int


class RateLimitError(Exception):
    status_code = 429


class AuthenticationError(Exception):
    status_code = 401


def _router(fake: FakeLLM, **kw) -> LLMRouter:
    return LLMRouter(settings, run_id="r", completion_fn=fake, **kw)


def test_failover_to_second_model_after_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "models_writer", "fake/a, fake/b")
    fake = FakeLLM({"writer": [RateLimitError("slow down"), RateLimitError("still"), "ok"]})
    assert _router(fake).complete_text("writer", MESSAGES) == "ok"
    assert [c["model"] for c in fake.calls] == ["fake/a", "fake/a", "fake/b"]
    assert ledger.llm_call_counts("r") == (3, 0)  # one row per attempt


def test_auth_error_raises_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "models_writer", "fake/a, fake/b")
    fake = FakeLLM({"writer": [AuthenticationError("bad key"), "never"]})
    with pytest.raises(LLMAuthError):
        _router(fake).complete_text("writer", MESSAGES)
    assert len(fake.calls) == 1


def test_structured_output_repair_turn() -> None:
    fake = FakeLLM({"oracle": ['{"value": "not a number"}', '```json\n{"value": 7}\n```']})
    assert _router(fake).complete_structured("oracle", MESSAGES, Answer).value == 7
    assert "did not validate" in fake.calls[1]["messages"][-1]["content"]


def test_identical_call_is_a_cache_hit() -> None:
    fake = FakeLLM({"writer": ["only once"]})
    router = _router(fake)
    assert router.complete_text("writer", MESSAGES) == "only once"
    assert router.complete_text("writer", MESSAGES) == "only once"
    assert len(fake.calls) == 1
    assert ledger.llm_call_counts("r") == (1, 1)


def test_budget_is_checked_before_each_call() -> None:
    fake = FakeLLM({"writer": ["unused"]})
    with pytest.raises(BudgetExceeded):
        _router(fake, budget=Budget(limit_usd=0.0)).complete_text("writer", MESSAGES)
    assert fake.calls == []


def test_complete_code_repairs_a_syntax_error() -> None:
    fake = FakeLLM({"writer": ["```python\ndef broken(:\n```", "```python\nx = 1\n```"]})
    assert _router(fake).complete_code("writer", MESSAGES) == "x = 1\n"


def test_tool_loop_is_capped_and_passes_reasoning_back() -> None:
    wants_tool = {"tool_calls": [{"name": "get_symbol", "arguments": {"name": "a"}}],
                  "reasoning_content": "thinking"}
    fake = FakeLLM({"writer": [wants_tool, wants_tool, "done"]})
    seen: list[str] = []
    answer = _router(fake).complete_text(
        "writer", MESSAGES, tools=[{"type": "function"}],
        tool_handler=lambda name, args: seen.append(name) or "result", max_tool_calls=2)
    assert answer == "done" and seen == ["get_symbol", "get_symbol"]
    assert fake.calls[-1]["tool_choice"] == "none"
    assert fake.calls[-1]["messages"][1]["reasoning_content"] == "thinking"


def test_reasoning_switch_follows_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "models_writer", "deepseek/deepseek-flash")
    monkeypatch.setattr(settings, "models_oracle", "deepseek/deepseek-flash")
    fake = FakeLLM({"writer": ["a"], "oracle": ["b"]})
    router = _router(fake)
    router.complete_text("writer", MESSAGES)
    router.complete_text("oracle", MESSAGES)
    assert [c["extra_body"]["thinking"]["type"] for c in fake.calls] == ["disabled", "enabled"]


def test_missing_model_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "models_writer", "")
    with pytest.raises(ValueError, match="TESTPULSE_MODELS_WRITER"):
        _router(FakeLLM({})).complete_text("writer", MESSAGES)
