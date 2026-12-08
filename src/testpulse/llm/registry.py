"""What each model can do, and how each role should call it."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ModelCapabilities:
    tool_calls: bool = True
    json_mode: bool = True
    max_output_tokens: int = 8000
    reasoning_on_params: dict = field(default_factory=dict)
    reasoning_off_params: dict = field(default_factory=dict)
    price_in_per_m: float | None = None  # USD, fallback when litellm cannot price
    price_out_per_m: float | None = None


# DeepSeek thinks by default; `thinking.type` switches it (api-docs.deepseek.com/guides/thinking_mode).
_DEEPSEEK_ON = {"extra_body": {"thinking": {"type": "enabled"}}}
_DEEPSEEK_OFF = {"extra_body": {"thinking": {"type": "disabled"}}}
# Peak-hour list prices (off-peak is half), so the budget never under-counts.
_FLASH = ModelCapabilities(max_output_tokens=32000, reasoning_on_params=_DEEPSEEK_ON,
                           reasoning_off_params=_DEEPSEEK_OFF, price_in_per_m=0.30,
                           price_out_per_m=1.20)

CAPABILITIES: dict[str, ModelCapabilities] = {
    "deepseek/deepseek-flash": _FLASH,
    "deepseek/deepseek-v4-flash": _FLASH,  # legacy alias of the flash model
    "deepseek/deepseek-v4-pro": ModelCapabilities(
        max_output_tokens=32000, reasoning_on_params=_DEEPSEEK_ON,
        reasoning_off_params=_DEEPSEEK_OFF),
}

ROLE_REASONING = {"setup_writer": True, "rule_reader": True, "writer": False, "oracle": True,
                  "equiv_judge": False, "triage_judge": True, "change_reader": True}
# setup_writer and rule_reader reason first: ShopLite's 7-model setup file used ~9.8k (M1 review)
# and a section with 19 rules ran past 16k (M2 live run).
ROLE_MAX_OUTPUT = {"writer": 8000, "setup_writer": 32000, "rule_reader": 32000, "oracle": 8000,
                   "equiv_judge": 2000, "triage_judge": 6000, "change_reader": 8000}


def capabilities_for(model: str) -> ModelCapabilities:
    return CAPABILITIES.get(model, ModelCapabilities())
