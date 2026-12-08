"""LLM router: per-role model list, failover, tool loop, response cache, cost and budget."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import structlog
from pydantic import BaseModel

from testpulse import ledger
from testpulse.config import Settings
from testpulse.llm.registry import ROLE_MAX_OUTPUT, ROLE_REASONING, capabilities_for

logger = structlog.get_logger(__name__)

# Use the price list shipped with litellm instead of downloading one when it is imported.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
# In its default "DEV" mode litellm loads a .env from the current directory, which under MCP is
# the repository under test.
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")

T = TypeVar("T", bound=BaseModel)

_TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
_TRANSIENT_NAMES = ("RateLimit", "Timeout", "APIConnection", "ServiceUnavailable",
                    "InternalServer", "ConnectionError")


class BudgetExceeded(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


class LLMAuthError(RuntimeError):
    """The provider rejected the key; every model on it would fail the same way."""


@dataclass
class Budget:
    limit_usd: float
    spent_usd: float = 0.0

    def check(self) -> None:
        if self.spent_usd >= self.limit_usd:
            raise BudgetExceeded(f"budget spent: ${self.spent_usd:.4f} of ${self.limit_usd:.4f}")


@dataclass
class _Reply:
    content: str
    tool_calls: list[Any]
    reasoning: str | None
    model: str
    cache_key: str | None = None
    cached: bool = False
    truncated: bool = False


def clean_json_code_fences(text: str) -> str:
    """Strips ``` fences, or cuts out the outermost JSON object from surrounding chatter."""
    raw = text.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    first, last = raw.find("{"), raw.rfind("}")
    return raw[first : last + 1] if first != -1 and last > first else raw


def extract_code(text: str) -> str:
    """The largest ```python block, or the whole text when there is no fence."""
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n([\s\S]*?)```", text, re.IGNORECASE)
    return (max(blocks, key=len) if blocks else text).strip() + "\n"


def _field(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _is_auth_error(exc: Exception) -> bool:
    return (getattr(exc, "status_code", None) in (401, 403)
            or type(exc).__name__ in ("AuthenticationError", "PermissionDeniedError"))


def _is_transient(exc: Exception) -> bool:
    return (getattr(exc, "status_code", None) in _TRANSIENT_STATUS
            or isinstance(exc, TimeoutError | ConnectionError)
            or any(n in type(exc).__name__ for n in _TRANSIENT_NAMES))


def _tool_call_dict(call: Any) -> dict[str, Any]:
    function = _field(call, "function")
    return {"id": _field(call, "id"), "type": "function",
            "function": {"name": _field(function, "name"),
                         "arguments": _field(function, "arguments") or "{}"}}


class LLMRouter:
    def __init__(self, settings: Settings, *, run_id: str | None = None, target: str | None = None,
                 budget: Budget | None = None, completion_fn: Callable[..., Any] | None = None):
        self.settings = settings
        self.run_id = run_id
        self.target = target
        self.budget = budget
        self._completion_fn = completion_fn

    # -- public ------------------------------------------------------------

    def complete_text(self, role: str, messages: list[dict], *, tools: list[dict] | None = None,
                      tool_handler: Callable[[str, str], str] | None = None,
                      max_tool_calls: int = 6) -> str:
        def once(model: str) -> str:
            if tools:
                return self._tool_loop(role, model, messages, tools, tool_handler, max_tool_calls)
            reply = self._call(role, model, messages)
            self._store(reply)
            return reply.content

        return self._failover(role, once)

    def complete_code(self, role: str, messages: list[dict], **kw: Any) -> str:
        text = self.complete_text(role, messages, **kw)
        code = extract_code(text)
        try:
            ast.parse(code)
            return code
        except SyntaxError as exc:
            repair = [*messages, {"role": "assistant", "content": text}, {
                "role": "user",
                "content": f"That code does not parse: SyntaxError line {exc.lineno}: {exc.msg}. "
                           "Reply with the corrected full file in one python code block.",
            }]
            return extract_code(self.complete_text(role, repair))

    def complete_structured(self, role: str, messages: list[dict], schema: type[T]) -> T:
        def once(model: str) -> T:
            conversation = list(messages)
            for attempt in (1, 2):
                reply = self._call(role, model, conversation, json_mode=True)
                try:
                    data = json.loads(clean_json_code_fences(reply.content), strict=False)
                    result = schema.model_validate(data)
                except ValueError as exc:  # includes pydantic.ValidationError
                    if attempt == 2:
                        raise LLMError(f"{model}: invalid JSON for {schema.__name__}: {exc}") from exc
                    conversation += [
                        {"role": "assistant", "content": reply.content},
                        {"role": "user", "content": f"Your JSON did not validate: {str(exc)[:600]}. "
                                                    "Reply with corrected JSON only."},
                    ]
                    continue
                self._store(reply)  # only answers that validated are cached
                return result
            raise AssertionError("unreachable")

        return self._failover(role, once)

    # -- internals -----------------------------------------------------------

    def _failover(self, role: str, once: Callable[[str], Any]) -> Any:
        errors: list[str] = []
        for model in self.settings.models_for(role):
            try:
                return once(model)
            except LLMError as exc:
                errors.append(str(exc))
                logger.warning("llm.model_failed", role=role, model=model, error=str(exc)[:300])
        raise LLMError(f"all models failed for role '{role}': " + " | ".join(errors)[:1500])

    def _tool_loop(self, role: str, model: str, messages: list[dict], tools: list[dict],
                   handler: Callable[[str, str], str] | None, max_calls: int) -> str:
        if handler is None:
            raise ValueError("tools need a tool_handler")
        conversation = list(messages)
        used = 0
        while True:
            reply = self._call(role, model, conversation, tools=tools,
                               tool_choice="none" if used >= max_calls else None)
            if not reply.tool_calls or used >= max_calls:
                if not reply.content.strip():
                    raise LLMError(f"{model}: no final answer after {used} tool calls")
                return reply.content
            calls = [_tool_call_dict(c) for c in reply.tool_calls]
            assistant: dict[str, Any] = {"role": "assistant", "content": reply.content,
                                         "tool_calls": calls}
            if reply.reasoning:  # DeepSeek rejects the next turn without it
                assistant["reasoning_content"] = reply.reasoning
            conversation.append(assistant)
            for call in calls:
                if used < max_calls:
                    result = handler(call["function"]["name"], call["function"]["arguments"])
                    used += 1
                else:
                    result = "ERROR: tool call limit reached; answer with what you have."
                conversation.append({"role": "tool", "tool_call_id": call["id"], "content": result})

    def _params(self, role: str, model: str) -> tuple[int, dict]:
        caps = capabilities_for(model)
        reasoning = caps.reasoning_on_params if ROLE_REASONING[role] else caps.reasoning_off_params
        return min(ROLE_MAX_OUTPUT[role], caps.max_output_tokens), dict(reasoning)

    def _call(self, role: str, model: str, messages: list[dict], *, tools: list[dict] | None = None,
              tool_choice: str | None = None, json_mode: bool = False) -> _Reply:
        """One logical request to one model: cache lookup, then up to two tries."""
        max_tokens, params = self._params(role, model)
        if json_mode and not tools and capabilities_for(model).json_mode:
            params["response_format"] = {"type": "json_object"}

        key = None
        if self.settings.llm_cache and not tools:
            key = hashlib.sha256(json.dumps(
                {"model": model, "messages": messages, "max_tokens": max_tokens, "params": params},
                sort_keys=True).encode("utf-8")).hexdigest()
            text = ledger.cache_get(key)
            if text is not None:
                self._log(role, model, key, cache_hit=True)
                return _Reply(text, [], None, model, key, cached=True)

        kwargs: dict[str, Any] = {
            "model": model, "messages": messages, "max_tokens": max_tokens,
            "timeout": self.settings.llm_timeout_seconds, "metadata": {"role": role}, **params,
        }
        if tools:
            kwargs["tools"] = tools
            if tool_choice:
                kwargs["tool_choice"] = tool_choice
        if model.startswith("deepseek/") and self.settings.deepseek_api_key:
            kwargs["api_key"] = self.settings.deepseek_api_key

        tries = max(1, min(2, self.settings.llm_max_retries))
        attempt = 0
        while True:
            if self.budget:
                self.budget.check()
            attempt += 1
            started = time.monotonic()
            try:
                response = self._completion()(**kwargs)
            except Exception as exc:  # noqa: BLE001 — classified below
                self._log(role, model, key, ok=False, error=str(exc)[:500],
                          latency_s=time.monotonic() - started)
                if _is_auth_error(exc):
                    raise LLMAuthError(f"LLM provider rejected the key for {model}: {exc}") from exc
                if "response_format" in kwargs and "response_format" in str(exc).lower():
                    del kwargs["response_format"]
                    attempt -= 1
                    continue
                if _is_transient(exc):
                    time.sleep(self.settings.llm_backoff_base_seconds * (2 ** (attempt - 1)))
                    if attempt < tries:
                        continue
                raise LLMError(f"{model}: {type(exc).__name__}: {str(exc)[:400]}") from exc
            return self._read(role, model, key, response, time.monotonic() - started, bool(tools))

    def _read(self, role: str, model: str, key: str | None, response: Any, latency: float,
              with_tools: bool) -> _Reply:
        choice = response.choices[0]
        message = choice.message
        usage = getattr(response, "usage", None)
        in_tokens = int(_field(usage, "prompt_tokens") or 0)
        out_tokens = int(_field(usage, "completion_tokens") or 0)
        cost = self._cost(model, response, in_tokens, out_tokens)
        if self.budget:
            self.budget.spent_usd += cost
        content = str(_field(message, "content") or "")
        tool_calls = list(_field(message, "tool_calls") or [])
        truncated = getattr(choice, "finish_reason", None) == "length"
        empty = not content.strip() and not (with_tools and tool_calls)
        self._log(role, model, key, in_tokens=in_tokens, out_tokens=out_tokens, cost_usd=cost,
                  latency_s=latency, ok=not empty,
                  error="empty response" if empty else ("truncated" if truncated else None))
        if truncated:
            logger.warning("llm.truncated", role=role, model=model, out_tokens=out_tokens)
        if empty:
            raise LLMError(f"{model}: empty response" + (" (output cut off)" if truncated else ""))
        reasoning = _field(message, "reasoning_content")
        return _Reply(content, tool_calls, reasoning if isinstance(reasoning, str) else None,
                      model, key, truncated=truncated)

    def _completion(self) -> Callable[..., Any]:
        if self._completion_fn is None:
            import litellm  # slow import, only needed for real calls

            self._completion_fn = litellm.completion
        return self._completion_fn

    @staticmethod
    def _cost(model: str, response: Any, in_tokens: int, out_tokens: int) -> float:
        try:
            import litellm

            litellm.suppress_debug_info = True  # no "Provider List" banner for unpriced models
            return float(litellm.completion_cost(completion_response=response, model=model))
        except Exception:  # noqa: BLE001 — model unknown to litellm
            caps = capabilities_for(model)
            if caps.price_in_per_m is None or caps.price_out_per_m is None:
                logger.warning("llm.cost_unknown", model=model)
                return 0.0
            return (in_tokens * caps.price_in_per_m + out_tokens * caps.price_out_per_m) / 1e6

    def _store(self, reply: _Reply) -> None:
        if reply.cache_key and not reply.cached and not reply.truncated:
            ledger.cache_put(reply.cache_key, reply.model, reply.content)

    def _log(self, role: str, model: str, key: str | None, **fields: Any) -> None:
        ledger.log_llm_call(run_id=self.run_id, target=self.target, role=role, model=model,
                            cache_key=key, **fields)
