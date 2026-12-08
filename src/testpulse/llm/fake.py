"""Scripted stand-in for litellm.completion, so the test suite runs offline."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any


class FakeLLM:
    """
    `script` maps a role to responses, used in order. An item is the reply text, an exception
    to raise, or a dict with `content` and/or `tool_calls` [{"name", "arguments"}].
    """

    def __init__(self, script: dict[str, list[str | dict | Exception]]):
        self.script = {role: list(items) for role, items in script.items()}
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> Any:
        role = kwargs["metadata"]["role"]
        self.calls.append(kwargs)
        if not self.script.get(role):
            raise AssertionError(f"FakeLLM: no response left for {role}")
        item = self.script[role].pop(0)
        if isinstance(item, Exception):
            raise item
        data = item if isinstance(item, dict) else {"content": item}
        tool_calls = [
            SimpleNamespace(
                id=f"call_{len(self.calls)}_{i}", type="function",
                function=SimpleNamespace(
                    name=c["name"],
                    arguments=c["arguments"] if isinstance(c["arguments"], str)
                    else json.dumps(c["arguments"])),
            )
            for i, c in enumerate(data.get("tool_calls") or [])
        ]
        message = SimpleNamespace(content=data.get("content", ""), tool_calls=tool_calls or None,
                                  reasoning_content=data.get("reasoning_content"))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message,
                                     finish_reason=data.get("finish_reason", "stop"))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
        )
