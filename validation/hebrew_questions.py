"""Hebrew Questions Validation Script.

Sends a predefined list of Hebrew questions to the /chat API endpoint
sequentially, captures full responses, and saves to a timestamped .txt file.

Usage:
    .venv\\Scripts\\python validation\\hebrew_questions.py
    .venv\\Scripts\\python validation\\hebrew_questions.py --alb-url http://vcomm-poc-alb-14166368.us-east-1.elb.amazonaws.com
    .venv\\Scripts\\python validation\\hebrew_questions.py --mode short
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

DEFAULT_ALB_URL = "http://vcomm-poc-alb-14166368.us-east-1.elb.amazonaws.com"

QUESTIONS = [
    "כמה אירועי אי-עצירה בעצור היו בחודש ינואר 2026?",
    "מה האירוע הכי דומיננטי בחודש ינואר 2026?",
    "מה הציון הממוצע לחודש ינואר 2026?",
    "כמה אירועי אי-עצירה בעצור היו בחודש נובמבר 2025?",
    "מה הציון הממוצע של כל הצי בחודש נובמבר 2025?",
    "כמה אירועים של כניסה מסוכנת לצומת היו בנובמבר 2025?",
    "מה המרחק הכולל שהיה בנובמבר 2025?",
    "האם יש מגמה משתנה של התנהגות הנהג 781583 לאורך התקופה של אוקטובר עד דצמבר 2025 או שהיא עקבית?",
    "האם יש ימים מסוימים ששם הגרף בעייתי (למשל בימי עומס כמו חמישי)?",
    "האם בדצמבר 2025 היו אירועים של אי-עצירה בעצור ברמת כל הצי?",
    "האם בינואר 2026 היו אירועים של בלימה חדה? ואם כן מאיזו טבלה הגיעו הנתונים?",
    "האם בחודש אוקטובר 2025 היו אירועים של בלימה חדה?",
]


def send_question(base_url: str, question: str, response_mode: str = "full") -> dict:
    """Send a single question to the /chat endpoint and return the parsed response."""
    url = f"{base_url}/chat"
    payload = {
        "message": question,
        "response_mode": response_mode,
    }
    resp = requests.post(url, json=payload, timeout=300)
    resp.raise_for_status()
    return resp.json()


def format_result(idx: int, question: str, response: dict, elapsed: float) -> str:
    """Format a single Q&A result for the output file."""
    lines = []
    lines.append("=" * 80)
    lines.append(f"QUESTION {idx}")
    lines.append("=" * 80)
    lines.append(question)
    lines.append("")
    lines.append("-" * 80)
    lines.append("RESPONSE")
    lines.append("-" * 80)
    lines.append(response.get("result", "(no result)"))
    lines.append("")

    tool_trace = response.get("tool_trace", [])
    if tool_trace:
        lines.append("-" * 80)
        lines.append(f"TOOL TRACE ({len(tool_trace)} tools used)")
        lines.append("-" * 80)
        for i, step in enumerate(tool_trace, 1):
            if isinstance(step, dict):
                tool_name = step.get("tool", "unknown")
                input_summary = step.get("input_summary", "")
                lines.append(f"  {i}. {tool_name}: {input_summary}")
            else:
                lines.append(f"  {i}. {step}")
        lines.append("")

    cost = response.get("cost", {})
    if cost:
        lines.append("-" * 80)
        lines.append("COST / METRICS")
        lines.append("-" * 80)
        lines.append(f"  Input tokens:  {cost.get('input_tokens', 'N/A')}")
        lines.append(f"  Output tokens: {cost.get('output_tokens', 'N/A')}")
        lines.append(f"  LLM cycles:    {cost.get('llm_cycles', 'N/A')}")
        lines.append(f"  Est. cost:     ${cost.get('estimated_cost_usd', 'N/A')}")
        lines.append("")

    lines.append(f"[Elapsed: {elapsed:.1f}s]")
    lines.append("")
    lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Hebrew Questions Validation")
    parser.add_argument("--alb-url", default=DEFAULT_ALB_URL, help="ALB base URL")
    parser.add_argument("--mode", default="full", choices=["full", "short"], help="Response mode")
    parser.add_argument("--delay", type=int, default=5, help="Seconds between questions")
    args = parser.parse_args()

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = Path(__file__).parent / f"hebrew_validation_{timestamp}.txt"

    log = logging.getLogger("hebrew")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    log.info("ALB URL: %s", args.alb_url)
    log.info("Response mode: %s", args.mode)
    log.info("Questions: %d", len(QUESTIONS))
    log.info("Output: %s", out_path)

    try:
        r = requests.get(f"{args.alb_url}/health", timeout=10)
        r.raise_for_status()
        log.info("Health check: %s", r.json())
    except Exception as e:
        log.error("Health check failed: %s", e)
        sys.exit(1)

    header = [
        f"Hebrew Questions Validation Run",
        f"Date: {datetime.now(timezone.utc).isoformat()}",
        f"ALB: {args.alb_url}",
        f"Mode: {args.mode}",
        f"Questions: {len(QUESTIONS)}",
        "",
        "",
    ]

    results_text = "\n".join(header)
    total_start = time.time()

    for idx, question in enumerate(QUESTIONS, 1):
        log.info("[%d/%d] Sending question...", idx, len(QUESTIONS))
        t0 = time.time()
        try:
            response = send_question(args.alb_url, question, args.mode)
            elapsed = time.time() - t0
            result_text = format_result(idx, question, response, elapsed)
            results_text += result_text
            log.info("  -> OK (%.1fs, %d chars)", elapsed, len(response.get("result", "")))
        except Exception as e:
            elapsed = time.time() - t0
            error_text = format_result(idx, question, {"result": f"ERROR: {e}"}, elapsed)
            results_text += error_text
            log.info("  -> ERROR: %s", e)

        if idx < len(QUESTIONS):
            time.sleep(args.delay)

    total_elapsed = time.time() - total_start

    footer = [
        "=" * 80,
        "SUMMARY",
        "=" * 80,
        f"Total questions: {len(QUESTIONS)}",
        f"Total time: {total_elapsed:.1f}s",
        f"Average per question: {total_elapsed / len(QUESTIONS):.1f}s",
        "",
    ]
    results_text += "\n".join(footer)

    out_path.write_text(results_text, encoding="utf-8")
    log.info("Results saved to: %s", out_path)
    log.info("Total time: %.1fs", total_elapsed)


if __name__ == "__main__":
    main()
