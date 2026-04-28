"""VCOMM Fleet Safety Analytics -- AgentCore entry point.

Wires the Strands Agent with the FastMCP fleet safety tools server
and the Playbook-driven system prompt, then exposes it as a
BedrockAgentCoreApp entrypoint.

All configuration is loaded from AWS Secrets Manager via ConfigLoader.

Per-request flow:
    1. Extract ``tenant_id`` from the incoming payload (or use default).
    2. Classify query (answerable vs out_of_scope).
    3. Checkout a warm MCP worker from the per-tenant pool.
    4. Create a lightweight per-request Agent bound to that worker.
    5. Execute via agent; return result + tool_trace + cost.
    6. Worker returned to pool automatically via context manager.

Ported from Alidade's ``agentcore_agent.py``.
"""

import logging
import os
import sys
import time
import traceback
import uuid
from typing import Any

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent
from strands.models import BedrockModel

from vcomm import audit
from vcomm.config import config, ConfigurationError
from vcomm.cost import (
    RequestCostRecord,
    calculate_cost,
    calculate_cycle_cost,
    emit_cost_log,
)
from vcomm.mcp_pool import mcp_pool
from vcomm.session import session_store
from vcomm.orchestration.orchestrator import classify_question
from vcomm.guard.jargon import strip_analyst_jargon
from vcomm.guard.recommendations import sanitize_recommendations
from vcomm.prompt.system_prompt import compose_system_prompt

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("vcomm.agentcore")


class _SuppressInvalidHTTP(logging.Filter):
    """Filter out uvicorn 'Invalid HTTP request' warnings caused by
    AWS health-check TCP probes that send no HTTP data."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "Invalid HTTP request received" not in record.getMessage()


logging.getLogger("uvicorn.error").addFilter(_SuppressInvalidHTTP())

TENANT_ERROR_MESSAGE = (
    "I'm unable to connect to the requested data source. "
    "It seems the tenant information provided may be incorrect. "
    "Please verify your tenant configuration and try again."
)
BUSY_MESSAGE = (
    "The system is currently busy processing other requests. "
    "Please try again shortly."
)

app = BedrockAgentCoreApp()

_prompt_cache: dict[str, str] = {}


def _get_system_prompt(tenant_id: str) -> str:
    """Get the system prompt for a tenant (cached)."""
    if tenant_id in _prompt_cache:
        return _prompt_cache[tenant_id]

    prompt = compose_system_prompt()
    _prompt_cache[tenant_id] = prompt
    logger.info("System prompt cached for tenant %s (%d chars)", tenant_id, len(prompt))
    return prompt


def _resolve_request_tenant(raw_tenant_id: str | None) -> str:
    """Resolve tenant_id from payload, environment, or default.

    For PoC, any non-empty tenant_id is accepted. In production, this
    would validate against a tenant registry (following Alidade's pattern).
    """
    if raw_tenant_id and raw_tenant_id.strip():
        return raw_tenant_id.strip()
    env_tid = os.getenv("TENANT_ID_DEFAULT", "").strip()
    if env_tid:
        return env_tid
    return "default"


def _extract_tool_trace(agent: Any) -> list[dict]:
    """Extract tool usage trace from the Strands agent conversation history."""
    trace: list[dict] = []
    try:
        messages = getattr(agent, "messages", None)
        if messages is None:
            cm = getattr(agent, "conversation_manager", None)
            if cm is not None:
                messages = getattr(cm, "conversation_history", [])

        if not messages:
            return trace

        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            for block in msg.get("content", []):
                if isinstance(block, dict) and "toolUse" in block:
                    tool = block["toolUse"]
                    trace.append({
                        "tool": tool.get("name", "unknown"),
                        "input_summary": _summarize_tool_input(tool.get("input", {})),
                        "input_full": _full_tool_input(tool.get("input", {})),
                    })
    except Exception:
        logger.debug("Could not extract tool trace", exc_info=True)
    return trace


def _summarize_tool_input(inp: dict) -> str:
    """Produce a short summary of tool input args."""
    parts: list[str] = []
    for k, v in inp.items():
        s = str(v)
        if len(s) > 60:
            s = s[:57] + "..."
        parts.append(f"{k}={s}")
    return ", ".join(parts)[:200]


def _full_tool_input(inp: dict) -> dict:
    """Return the complete tool input dict (no truncation) for trace logging."""
    return {k: str(v) for k, v in inp.items()}


def _extract_full_metrics(
    response: Any,
    tool_trace: list[dict],
    category: str,
) -> dict:
    """Extract complete transparency metrics from Strands AgentResult."""
    result: dict = {
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "llm_cycles": 0,
        "per_cycle_tokens": [],
        "tool_stats": {},
        "pipeline": [],
    }

    try:
        metrics = getattr(response, "metrics", None)
        if metrics is None:
            return result

        acc = getattr(metrics, "accumulated_usage", None) or {}
        result["input_tokens"] = acc.get("inputTokens", 0)
        result["output_tokens"] = acc.get("outputTokens", 0)
        result["cache_read_tokens"] = acc.get("cacheReadInputTokens", 0)
        result["cache_write_tokens"] = acc.get("cacheWriteInputTokens", 0)

        result["llm_cycles"] = getattr(metrics, "cycle_count", 0)

        durations = getattr(metrics, "cycle_durations", []) or []
        invocations = getattr(metrics, "agent_invocations", []) or []
        cycles_data: list = []
        if invocations:
            cycles_data = getattr(invocations[0], "cycles", []) or []

        per_cycle: list[dict] = []
        for idx, cycle in enumerate(cycles_data):
            cycle_usage = getattr(cycle, "usage", {}) or {}
            c_in = cycle_usage.get("inputTokens", 0)
            c_out = cycle_usage.get("outputTokens", 0)
            c_dur = durations[idx] if idx < len(durations) else 0.0
            per_cycle.append({
                "cycle": idx + 1,
                "input_tokens": c_in,
                "output_tokens": c_out,
                "cost_usd": round(calculate_cycle_cost(c_in, c_out), 6),
                "duration_seconds": round(c_dur, 3),
            })
        result["per_cycle_tokens"] = per_cycle

        raw_tool_metrics = getattr(metrics, "tool_metrics", {}) or {}
        tool_stats: dict = {}
        for tool_name, tm in raw_tool_metrics.items():
            tool_stats[tool_name] = {
                "calls": getattr(tm, "call_count", 0),
                "successes": getattr(tm, "success_count", 0),
                "errors": getattr(tm, "error_count", 0),
                "total_time_seconds": round(getattr(tm, "total_time", 0.0), 3),
            }
        result["tool_stats"] = tool_stats

        result["pipeline"] = _build_pipeline(category, per_cycle, tool_trace)

    except Exception:
        logger.debug("Could not extract full metrics", exc_info=True)

    return result


def _build_pipeline(
    category: str,
    per_cycle: list[dict],
    tool_trace: list[dict],
) -> list[dict]:
    """Build the ordered pipeline array interleaving LLM cycles and tool executions."""
    pipeline: list[dict] = []
    step = 1

    pipeline.append({"step": step, "stage": "classification", "has_cost": False, "detail": category})
    step += 1
    pipeline.append({"step": step, "stage": "prompt_loading", "has_cost": False})
    step += 1

    for idx, cycle in enumerate(per_cycle):
        tool_name = None
        if idx < len(tool_trace):
            tool_name = tool_trace[idx].get("tool")

        pipeline.append({
            "step": step,
            "stage": "llm_cycle",
            "cycle": cycle["cycle"],
            "has_cost": True,
            "input_tokens": cycle["input_tokens"],
            "output_tokens": cycle["output_tokens"],
            "cost_usd": cycle["cost_usd"],
            "duration_seconds": cycle["duration_seconds"],
            "tool_invoked": tool_name,
        })
        step += 1

        if tool_name is not None:
            pipeline.append({
                "step": step,
                "stage": "tool_execution",
                "has_cost": False,
                "tool": tool_name,
            })
            step += 1

    pipeline.append({"step": step, "stage": "response_returned", "has_cost": False})
    return pipeline


@app.entrypoint
def invoke(payload: dict) -> dict:
    request_id = f"req-{int(time.time() * 1000)}"
    start = time.time()
    query = payload.get("prompt", payload.get("query", ""))
    raw_tenant_id = payload.get("tenant_id")
    session_id = payload.get("session_id") or str(uuid.uuid4())

    logger.info("REQUEST [%s] Query: %s (session=%s)", request_id, query[:100], session_id)

    # -- Step 0: Validate config is available --------------------------------
    try:
        config.validate_startup()
        cfg_versions = config.config_versions
    except ConfigurationError as exc:
        logger.critical("Configuration unavailable: %s", exc)
        return {"result": "System configuration error. Please contact support."}

    # -- Step 1: Resolve tenant (PoC: accept any non-empty or use default) ---
    resolved_tenant_id = _resolve_request_tenant(raw_tenant_id)
    logger.info("Tenant resolved: %s", resolved_tenant_id)

    # -- Step 2: Classify question -------------------------------------------
    category, content = classify_question(query)
    logger.info("Classification: %s", category)

    if category == "out_of_scope":
        elapsed_ms = round((time.time() - start) * 1000)
        audit.log_request(
            request_id, resolved_tenant_id, "classify", "out_of_scope", elapsed_ms, ""
        )
        return {"result": content}

    # -- Step 3: Get system prompt and invoke agent --------------------------
    response_mode = payload.get("response_mode", "full")
    system_prompt = _get_system_prompt(resolved_tenant_id)

    is_short_mode = response_mode == "short"
    if is_short_mode:
        short_instruction = (
            "Reply with EXACTLY ONE sentence. No headers, no sections, "
            "no markdown formatting, no bullet points. Just one plain sentence."
        )
        system_prompt = system_prompt.replace(
            "Every response MUST follow this structure:\n"
            "1. **Answer** -- Direct, clear answer to the question.\n"
            "2. **Insights & Context** -- Additional meaningful context (driver vs fleet, trends, risk level).\n"
            "3. **Evidence** -- Concrete supporting data points (counts, scores, timestamps, locations).\n"
            "4. **Methodology** -- How the conclusion was derived (tables used, logic applied, time range, completeness).\n"
            "5. **Recommendations** -- Actionable suggestions (driver coaching, operational improvements).\n"
            "6. **Relevant Statistics** -- Comparative stats (fleet averages, trends, percentiles).",
            short_instruction,
        )
        system_prompt = system_prompt.replace(
            "Follow the mandatory 6-section response format: Answer, Insights & Context, "
            "Evidence, Methodology, Recommendations, Relevant Statistics.",
            short_instruction,
        )
        logger.info("Response mode: short (one-line)")

    tool_trace: list[dict] = []
    full_metrics: dict = {}
    estimated_cost: float = 0.0

    try:
        with mcp_pool.checkout(resolved_tenant_id) as mcp_client:
            model_cfg = config.app_config.get("model", {})
            model_id = model_cfg.get("model_id")
            agent_kwargs: dict[str, Any] = {
                "tools": [mcp_client],
                "system_prompt": system_prompt,
            }
            if model_id:
                bedrock_model = BedrockModel(model_id=model_id)
                agent_kwargs["model"] = bedrock_model

            prev_messages = session_store.get_messages(resolved_tenant_id, session_id)
            if prev_messages:
                agent_kwargs["messages"] = prev_messages
                logger.info(
                    "Loaded %d previous messages for session %s",
                    len(prev_messages),
                    session_id,
                )

            agent = Agent(**agent_kwargs)

            effective_query = query
            if is_short_mode:
                effective_query = (
                    f"{query}\n\n"
                    "[IMPORTANT: Reply in ONE sentence only. No headers, no sections, "
                    "no bullet points, no markdown. Just one plain data-backed sentence.]"
                )

            t0 = time.time()
            response = agent(effective_query)
            agent_ms = round((time.time() - t0) * 1000)
            result = str(response)
            status = "ok"

            try:
                sanitized, was_rewritten, guard_findings = sanitize_recommendations(result)
                if was_rewritten:
                    logger.warning(
                        "recommendations guard rewrote response [%s]: removed=%d patterns=%s",
                        request_id,
                        guard_findings.bullets_removed,
                        sorted({h["pattern"] for h in guard_findings.blacklisted_hits}),
                    )
                    result = sanitized
            except Exception:
                logger.exception(
                    "recommendations guard failed [%s]; passing response through unchanged",
                    request_id,
                )
            try:
                result = strip_analyst_jargon(result)
            except Exception:
                logger.debug("jargon strip failed (non-fatal)", exc_info=True)

            try:
                session_store.save_messages(
                    resolved_tenant_id, session_id, agent.messages
                )
            except Exception:
                logger.debug("Failed to save session messages (non-fatal)", exc_info=True)

            tool_trace = _extract_tool_trace(agent)
            full_metrics = _extract_full_metrics(response, tool_trace, category)
            estimated_cost = calculate_cost(
                input_tokens=full_metrics.get("input_tokens", 0),
                output_tokens=full_metrics.get("output_tokens", 0),
                thinking_tokens=full_metrics.get("thinking_tokens", 0),
            )

            logger.info(
                "Agent completed in %dms, response: %d chars, tools: %d, "
                "cycles: %d, cost: $%.4f, session: %s",
                agent_ms,
                len(result),
                len(tool_trace),
                full_metrics.get("llm_cycles", 0),
                estimated_cost,
                session_id,
            )

            import json as _json_mod
            logger.info(
                "FULL_TOOL_TRACE [%s]: %s",
                request_id,
                _json_mod.dumps(tool_trace, default=str),
            )

    except TimeoutError:
        elapsed_ms = round((time.time() - start) * 1000)
        logger.warning("Pool checkout timeout for tenant %s", resolved_tenant_id)
        audit.log_request(
            request_id, resolved_tenant_id, "pool_checkout", "timeout", elapsed_ms, "busy"
        )
        return {"result": BUSY_MESSAGE}

    except Exception as exc:
        elapsed_ms = round((time.time() - start) * 1000)
        logger.error("EXCEPTION: %s\n%s", exc, traceback.format_exc())
        audit.log_request(
            request_id, resolved_tenant_id, "agent_invoke", "error", elapsed_ms, str(exc)
        )
        return {"result": "An error occurred while processing your question."}

    # -- Step 4: Final audit + cost logging ----------------------------------
    elapsed_ms = round((time.time() - start) * 1000)
    logger.info(
        "REQUEST [%s] %s | %dms | %d chars | cfg=%s",
        request_id, status, elapsed_ms, len(result), cfg_versions,
    )

    tool_names = [t["tool"] for t in tool_trace]

    audit.log_request_complete(
        request_id=request_id,
        tenant_id=resolved_tenant_id,
        query=query,
        response_length=len(result),
        status=status,
        latency_ms=elapsed_ms,
        category=category,
        tool_calls=tool_trace,
        token_usage=full_metrics,
        estimated_cost_usd=estimated_cost,
        config_version=cfg_versions,
        llm_cycles=full_metrics.get("llm_cycles", 0),
        per_cycle_tokens=full_metrics.get("per_cycle_tokens", []),
        tool_stats=full_metrics.get("tool_stats", {}),
    )

    cost_data = {
        "input_tokens": full_metrics.get("input_tokens", 0),
        "output_tokens": full_metrics.get("output_tokens", 0),
        "thinking_tokens": full_metrics.get("thinking_tokens", 0),
        "tool_call_count": len(tool_trace),
        "tool_names": tool_names,
        "estimated_cost_usd": round(estimated_cost, 6),
        "llm_cycles": full_metrics.get("llm_cycles", 0),
        "per_cycle_tokens": full_metrics.get("per_cycle_tokens", []),
        "tool_stats": full_metrics.get("tool_stats", {}),
        "pipeline": full_metrics.get("pipeline", []),
        "cache_read_tokens": full_metrics.get("cache_read_tokens", 0),
        "cache_write_tokens": full_metrics.get("cache_write_tokens", 0),
    }

    emit_cost_log(RequestCostRecord(
        request_id=request_id,
        tenant_id=resolved_tenant_id,
        question_category=category,
        input_tokens=full_metrics.get("input_tokens", 0),
        output_tokens=full_metrics.get("output_tokens", 0),
        thinking_tokens=full_metrics.get("thinking_tokens", 0),
        tool_call_count=len(tool_trace),
        tool_names=tool_names,
        estimated_cost_usd=estimated_cost,
        latency_ms=elapsed_ms,
        config_version=cfg_versions,
        llm_cycles=full_metrics.get("llm_cycles", 0),
        per_cycle_tokens=full_metrics.get("per_cycle_tokens", []),
        tool_stats=full_metrics.get("tool_stats", {}),
        pipeline=full_metrics.get("pipeline", []),
    ))

    return {
        "result": result,
        "session_id": session_id,
        "tool_trace": tool_trace,
        "cost": cost_data,
    }


if __name__ == "__main__":
    logger.info("Starting VCOMM Fleet Safety Analytics AgentCore Backend...")
    logger.info("Python: %s", sys.executable)
    app.run()
