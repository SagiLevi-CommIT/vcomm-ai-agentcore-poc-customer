"""Structured audit logger for per-request lifecycle tracking.

Emits one JSON log line per event to the ``vcomm.audit`` logger,
which CloudWatch Logs Insights can query natively.

Two logging levels:

- ``log_request`` -- lightweight, emitted for every lifecycle event
  (tenant validation, classification, pool checkout, errors).
- ``log_request_complete`` -- full lifecycle record emitted once per
  successful agent invocation, including tool trace, token usage,
  cost, and config version.

Ported from Alidade's ``alidade.audit``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone

logger = logging.getLogger("vcomm.audit")

_FULL_LOGGING = os.getenv("DEBUG_FULL_LOGGING") == "1"


def log_request(
    request_id: str,
    tenant_id: str | None,
    operation: str,
    status: str,
    latency_ms: int,
    detail: str = "",
) -> None:
    """Emit a lightweight structured audit record."""
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "epoch_ms": int(time.time() * 1000),
        "request_id": request_id,
        "tenant_id": tenant_id,
        "operation": operation,
        "status": status,
        "latency_ms": latency_ms,
        "detail": detail,
    }
    logger.info(json.dumps(record, default=str))


def log_request_complete(
    request_id: str,
    tenant_id: str,
    query: str,
    response_length: int,
    status: str,
    latency_ms: int,
    category: str = "",
    tool_calls: list[dict] | None = None,
    token_usage: dict | None = None,
    estimated_cost_usd: float = 0.0,
    config_version: str = "",
    error: str | None = None,
    llm_cycles: int = 0,
    per_cycle_tokens: list[dict] | None = None,
    tool_stats: dict | None = None,
) -> None:
    """Emit a full lifecycle audit record for a completed request."""
    record: dict = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "epoch_ms": int(time.time() * 1000),
        "request_id": request_id,
        "tenant_id": tenant_id,
        "query_length": len(query),
        "response_length": response_length,
        "status": status,
        "latency_ms": latency_ms,
        "category": category,
        "tool_call_count": len(tool_calls) if tool_calls else 0,
        "tool_names": [
            t.get("tool", t.get("name", "?")) for t in (tool_calls or [])
        ],
        "input_tokens": (token_usage or {}).get("input_tokens", 0),
        "output_tokens": (token_usage or {}).get("output_tokens", 0),
        "estimated_cost_usd": round(estimated_cost_usd, 6),
        "config_version": config_version,
        "llm_cycles": llm_cycles,
        "per_cycle_tokens": per_cycle_tokens or [],
        "tool_stats": tool_stats or {},
    }
    if error:
        record["error"] = error[:500]
    if tool_calls:
        record["tool_calls_full"] = tool_calls
    record["query_text"] = query[:2000]
    logger.info(json.dumps(record, default=str))
