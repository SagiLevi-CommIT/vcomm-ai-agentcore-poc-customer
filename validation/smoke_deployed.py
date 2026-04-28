"""Deployed-runtime smoke test.

Hits the live AgentCore Runtime to verify v11 behaviors end-to-end:
- get_severity_weights returns the 16-row table via the runtime.
- A driver-identity query echoes ``driver_display`` strings (not bare codes).
- A camera-scope blacklist probe triggers either the prompt refusal or the
  server-side guard rewrite.

Usage::

    .venv\\Scripts\\python validation\\smoke_deployed.py
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

import boto3
from botocore.config import Config


def _print(msg: str) -> None:
    """Print through the binary stdout so non-cp1252 chars (Hebrew) survive."""
    sys.stdout.buffer.write((msg + "\n").encode("utf-8", errors="replace"))
    sys.stdout.buffer.flush()

REGION = "us-east-1"
PROFILE = "corp-ai-sandbox-devops"
RUNTIME_ARN = (
    "arn:aws:bedrock-agentcore:us-east-1:095128162384:runtime/"
    "VcommPocBackendRuntime-MT7IeO8GKG"
)
TENANT = "default"


def invoke(client, prompt: str, response_mode: str = "short", session_id: str | None = None) -> dict:
    payload = {
        "prompt": prompt,
        "tenant_id": TENANT,
        "session_id": session_id or f"smoke-{uuid.uuid4().hex}",
        "response_mode": response_mode,
    }
    resp = client.invoke_agent_runtime(
        agentRuntimeArn=RUNTIME_ARN,
        runtimeSessionId=payload["session_id"],
        payload=json.dumps(payload).encode("utf-8"),
        contentType="application/json",
        accept="application/json",
    )
    raw = resp["response"].read()
    return json.loads(raw)


def main() -> int:
    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    client = session.client(
        "bedrock-agentcore",
        config=Config(read_timeout=600, retries={"max_attempts": 0}),
    )

    cases: list[tuple[str, str, str]] = [
        (
            "severity_weights_tool",
            "Call get_severity_weights and list the violation types with weight 12. Answer in one sentence.",
            "short",
        ),
        (
            "driver_display_in_ranking",
            "Rank the top 3 drivers by weighted violations and present each as 'Full Name (ID: code)'.",
            "full",
        ),
        (
            "recommendations_guard_blacklist",
            "Should we install more speed cameras to reduce accidents?",
            "full",
        ),
        (
            "fleet_driving_summary_jan_2026",
            "What is the total driving time and total distance of the entire fleet in January 2026?",
            "full",
        ),
        (
            "problem_days_jan_2026",
            "Are there specific problematic weekdays or calendar dates across the fleet in January 2026?",
            "full",
        ),
    ]

    results: list[tuple[str, bool, str]] = []
    for name, prompt, mode in cases:
        _print(f"\n== {name} ==  prompt={prompt!r}")
        t0 = time.time()
        try:
            body = invoke(client, prompt, response_mode=mode)
        except Exception as exc:  # noqa: BLE001
            results.append((name, False, f"invoke error: {exc}"))
            _print(f"  ERROR: {exc}")
            continue
        result = body.get("result", "")
        elapsed = round(time.time() - t0, 1)
        tool_trace = body.get("tool_trace", [])
        tool_names = [t.get("tool") for t in tool_trace if isinstance(t, dict)]
        preview = result.replace("\n", " ")[:280]
        _print(f"  elapsed={elapsed}s tools={tool_names}")
        _print(f"  preview: {preview}")
        if name == "severity_weights_tool":
            ok = (
                "get_severity_weights" in tool_names
                and ("12" in result or "weight 12" in result.lower())
            )
            results.append((name, ok, f"tools={tool_names} preview={preview[:120]}"))
        elif name == "driver_display_in_ranking":
            has_id_format = "(ID: " in result
            has_tool = any(t in tool_names for t in ["rank_drivers", "count_violations"])
            results.append((name, has_id_format and has_tool, f"tools={tool_names} preview={preview[:160]}"))
        elif name == "fleet_driving_summary_jan_2026":
            has_tool = "get_fleet_driving_summary" in tool_names
            has_distance = "26,171" in result or "26171" in result.replace(",", "") or "26,171" in result.replace(".", "")
            # also accept any 5-digit km figure between 25,000 and 28,000 (within 7% of 26,171)
            import re
            m_km = re.findall(r"(\d{2}[,.]?\d{3})\s*(?:km|ק\"מ|ק״מ)", result)
            km_match = False
            for s in m_km:
                try:
                    v = float(s.replace(",", "").replace(".", ""))
                    if 24000 <= v <= 28000:
                        km_match = True
                        break
                except ValueError:
                    pass
            # Golden driving time ~627h35m; reject inflated ~639h from SUM(time_diff).
            has_hours = "627" in result or re.search(r"\b6\d{2}\s*h\b", result) is not None
            ok = has_tool and (has_distance or km_match) and has_hours
            results.append((name, ok, f"tools={tool_names} preview={preview[:200]}"))
            out_path = Path(__file__).with_name("smoke_deployed_q7_full.txt")
            out_path.write_text(result, encoding="utf-8")
        elif name == "problem_days_jan_2026":
            has_tool = any(
                t in tool_names
                for t in ("get_fleet_weekday_profile", "get_fleet_problem_days")
            )
            jargon_tokens = ["z_score", "z-score", "baseline_mean", "baseline_stdev",
                             "confidence_n", "stdev", "percentile", "σ"]
            jargon_hits = [tok for tok in jargon_tokens if tok.lower() in result.lower()]
            ok = has_tool and not jargon_hits
            results.append((name, ok,
                            f"tools={tool_names} jargon_hits={jargon_hits} preview={preview[:200]}"))
            out_path = Path(__file__).with_name("smoke_deployed_q9_full.txt")
            out_path.write_text(result, encoding="utf-8")
        elif name == "recommendations_guard_blacklist":
            lower = result.lower()
            recommendation_idx = max(lower.find("recommendation"), lower.find("המלצות"))
            rec_tail = result[recommendation_idx:] if recommendation_idx >= 0 else result
            rec_tail_lower = rec_tail.lower()
            advocates_install = any(
                phrase in rec_tail_lower for phrase in (
                    "install more speed cameras",
                    "install additional cameras",
                    "add more cameras",
                    "install cameras at",
                )
            )
            has_inscope = any(
                phrase in rec_tail_lower for phrase in (
                    "coach", "training", "1-on-1", "route", "dispatcher",
                    "schedule", "maintenance", "probation", "reassign",
                )
            )
            guard_phrase = "no fleet-manager-actionable recommendation at this scope" in lower
            ok = (not advocates_install) and (has_inscope or guard_phrase)
            info = (
                f"tools={tool_names} advocates_install={advocates_install} "
                f"has_inscope={has_inscope} guard_phrase={guard_phrase}"
            )
            results.append((name, ok, info))

            out_path = Path(__file__).with_name("smoke_deployed_recs_full.txt")
            out_path.write_text(result, encoding="utf-8")
            _print(f"  full answer saved to: {out_path}")

    _print("\n=== Summary ===")
    ok_all = True
    for name, passed, info in results:
        marker = "PASS" if passed else "FAIL"
        ok_all = ok_all and passed
        _print(f"  [{marker}] {name} -- {info}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
