"""Token cost tracking and estimation for Bedrock model usage.

Provides per-request cost calculation based on input/output/thinking
token counts and configurable pricing from Secrets Manager.

Ported from Alidade's ``alidade.cost.tracker``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field

logger = logging.getLogger("vcomm.cost")

# Claude Sonnet 4 pricing (per 1K tokens) -- defaults, overridable via config
_DEFAULT_INPUT_PER_1K = 0.003
_DEFAULT_OUTPUT_PER_1K = 0.015
_DEFAULT_THINKING_PER_1K = 0.003  # thinking tokens billed at input rate


def _pricing() -> dict:
    """Load pricing from Secrets Manager config, with defaults."""
    try:
        from vcomm.config import config
        return config.app_config.get("pricing", {})
    except Exception:
        return {}


def calculate_cost(
    input_tokens: int = 0,
    output_tokens: int = 0,
    thinking_tokens: int = 0,
) -> float:
    """Calculate estimated cost in USD for a request."""
    pricing = _pricing()
    input_rate = pricing.get("input_per_1k", _DEFAULT_INPUT_PER_1K)
    output_rate = pricing.get("output_per_1k", _DEFAULT_OUTPUT_PER_1K)
    thinking_rate = pricing.get("thinking_per_1k", _DEFAULT_THINKING_PER_1K)

    cost = (
        (input_tokens / 1000) * input_rate
        + (output_tokens / 1000) * output_rate
        + (thinking_tokens / 1000) * thinking_rate
    )
    return round(cost, 6)


def calculate_cycle_cost(input_tokens: int, output_tokens: int) -> float:
    """Calculate cost for a single LLM cycle."""
    return calculate_cost(input_tokens=input_tokens, output_tokens=output_tokens)


@dataclass
class RequestCostRecord:
    request_id: str = ""
    tenant_id: str = ""
    question_category: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    tool_call_count: int = 0
    tool_names: list[str] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    latency_ms: int = 0
    config_version: str = ""
    llm_cycles: int = 0
    per_cycle_tokens: list[dict] = field(default_factory=list)
    tool_stats: dict = field(default_factory=dict)
    pipeline: list[dict] = field(default_factory=list)


def emit_cost_log(record: RequestCostRecord) -> None:
    """Emit a structured cost log entry."""
    logger.info(json.dumps(asdict(record), default=str))
