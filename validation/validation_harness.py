"""
VCOMM Fleet Safety Analytics -- Validation Harness

Sends each question from questions.json to an AgentCore Runtime endpoint,
evaluates the answer with an LLM judge, and writes results to a JSONL file.

Features:
- Dynamic driver ID substitution: questions with {DRIVER_ID} are expanded to
  multiple runs using real driver IDs sampled at random.
- Resume support: tracks completed (question_id, driver_id) pairs and skips
  already-evaluated combinations.
- No-data-valid handling: questions targeting empty tables (e.g., red_light)
  are scored YES when the agent correctly reports no data.
- Markdown summary grouped by category and by driver.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

AGENTCORE_RUNTIME_ARN = os.getenv(
    "AGENTCORE_RUNTIME_ARN",
    "arn:aws:bedrock-agentcore:us-east-1:095128162384:runtime/VcommPocBackendRuntime-MT7IeO8GKG",
)
DEFAULT_TENANT_ID = "default"
EVALUATOR_MODEL_ID = "us.anthropic.claude-opus-4-6-v1"
DEFAULT_DELAY = 15
DEFAULT_EVAL_REGION = "us-east-1"

QUESTIONS_PATH = Path(__file__).parent / "questions.json"
RESULTS_PATH = Path(__file__).parent / "results.jsonl"
SUMMARY_PATH = Path(__file__).parent / "summary.md"

KNOWN_DRIVER_IDS: list[str] = [
    "23889501", "311589", "311650", "322342", "35132102",
    "35144202", "365048", "382960", "420010", "4309508",
    "510245", "651428", "652887", "656789", "72828402",
    "72841902", "781583", "818179", "823472", "838227",
]

NO_DATA_PHRASES = [
    "no data",
    "no records",
    "no events found",
    "no violations found",
    "table is empty",
    "no entries",
    "no results",
    "0 events",
    "0 violations",
    "zero events",
    "zero violations",
    "does not have any",
    "no red light",
    "no matching",
    "couldn't find any",
    "could not find any",
    "not available",
    "no information",
]

EVALUATOR_SYSTEM_PROMPT = """\
You are an expert fleet safety analytics evaluator. You are assessing whether
an AI fleet safety assistant correctly answered a user's question based on
real driver behavioral data from DynamoDB.

IMPORTANT CONTEXT about this fleet data:
- Data comes from 14 DynamoDB tables tracking driving events (violations, maneuvers, etc.)
- 44,571 total violations across 75 unique drivers and 10 vehicles.
- Data covers various periods from December 2024 through March 2026 (varies by table).
- avg_driver_score ranges from 0-100 (higher is better, fleet mean ~88-92).
- Tables are independent (no physical joins). Fleet queries use Athena over S3.
- Some tables are EMPTY (red_light, line_passing, No_Left_Turn, No_Right_Turn).
- Different violation types cover different time windows.

{no_data_context}

Evaluate whether the answer is correct and useful. Consider:
- Does it directly address what was asked?
- Does it use actual data from tools (not hallucinated numbers)?
- Does it provide specific data points (counts, scores, locations)?
- Does it add relevant context (fleet comparison, trends, risk level)?
- If data is limited or a table is empty, does it handle that gracefully?
- An answer that correctly identifies empty tables AND provides analysis from
  available data is a YES.

COVERAGE CHECKS (critical for "total" or "all" questions):
- For questions asking about "total", "all", or "overall" violations:
  The answer MUST mention multiple violation types, not just one.
  An answer that only reports one violation type for a "total" question is PARTIAL at best.
- For time-range questions: The answer must use the REQUESTED time range,
  not a default 30-day window.
- For per-driver questions: The answer should cover ALL relevant violation types
  for that driver, not just one.
- If the answer says "no data" but the expected insight says data exists, mark as NO.

Respond with EXACTLY this format (no other text before or after):
VERDICT: <verdict>
REASON: <one or two sentences explaining your assessment>

Where <verdict> is one of: YES, PARTIAL, NO

Definitions:
- YES: The answer addresses the question with specific data from tools, sound
methodology, and actionable insight. It provides concrete numbers.
- PARTIAL: The answer attempts to address the question but has methodology
errors, uses wrong data, fails to provide concrete numbers when possible,
or answers only a SUBSET of what was asked (e.g., one violation type when all were requested).
- NO: The answer is wrong, irrelevant, refuses when it shouldn't, hallucinates
data not from tools, or concludes "no data" when data actually exists.\
"""

logger = logging.getLogger("vcomm-validation")

# ---------------------------------------------------------------------------
# Driver ID helpers
# ---------------------------------------------------------------------------


def get_driver_pool(override_csv: str | None = None) -> list[str]:
    """Return the list of driver IDs to use. *override_csv* takes precedence."""
    if override_csv:
        return [d.strip() for d in override_csv.split(",") if d.strip()]
    return list(KNOWN_DRIVER_IDS)


def expand_questions(
    questions: list[dict],
    driver_pool: list[str],
) -> list[dict]:
    """Expand questions that need driver IDs into concrete (question, driver) pairs.

    Each returned dict has all original fields plus:
      - ``resolved_question``: the question text with {DRIVER_ID} replaced
      - ``driver_id``: the substituted driver ID (or ``"fleet"`` for fleet-wide questions)
    """
    expanded: list[dict] = []
    for q in questions:
        if q.get("requires_driver_id"):
            sample_count = min(
                q.get("multi_driver_sample_count", 1),
                len(driver_pool),
            )
            sampled = random.sample(driver_pool, sample_count)
            for did in sampled:
                entry = dict(q)
                entry["resolved_question"] = q["question"].replace("{DRIVER_ID}", did)
                entry["driver_id"] = did
                expanded.append(entry)
        else:
            entry = dict(q)
            entry["resolved_question"] = q["question"]
            entry["driver_id"] = "fleet"
            expanded.append(entry)
    return expanded


# ---------------------------------------------------------------------------
# AgentCore invocation
# ---------------------------------------------------------------------------


def _invoke_once(
    client: Any,
    runtime_arn: str,
    question: str,
    tenant_id: str,
    session_id: str,
) -> dict:
    """Single invocation against the AgentCore Runtime endpoint.

    Returns the full parsed response dict (with 'result', 'tool_trace', 'cost').
    """
    payload_dict = {
        "prompt": question,
        "tenant_id": tenant_id,
        "session_id": session_id,
    }
    response = client.invoke_agent_runtime(
        agentRuntimeArn=runtime_arn,
        runtimeSessionId=session_id,
        payload=json.dumps(payload_dict).encode("utf-8"),
        contentType="application/json",
        accept="application/json",
    )
    body = response["response"].read()
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    parsed = json.loads(body)
    if isinstance(parsed, dict) and "result" in parsed:
        return parsed
    return {"result": body}


def send_question(
    client: Any,
    runtime_arn: str,
    question: str,
    tenant_id: str,
    session_id: str,
    max_retries: int = 3,
    throttle_wait: int = 30,
) -> dict:
    """Send a question with throttle retry. Returns full response dict."""
    for attempt in range(1, max_retries + 1):
        try:
            return _invoke_once(client, runtime_arn, question, tenant_id, session_id)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "ThrottlingException" and attempt < max_retries:
                wait = throttle_wait * attempt
                logger.warning(
                    "Throttled (attempt %d/%d) — waiting %ds",
                    attempt, max_retries, wait,
                )
                time.sleep(wait)
            else:
                raise
    return {"result": ""}


# ---------------------------------------------------------------------------
# No-data detection
# ---------------------------------------------------------------------------


def _answer_says_no_data(answer: str) -> bool:
    """Return True when the answer clearly states there is no data."""
    lower = answer.lower()
    return any(phrase in lower for phrase in NO_DATA_PHRASES)


# ---------------------------------------------------------------------------
# LLM Evaluator
# ---------------------------------------------------------------------------


def evaluate_answer(
    question: str,
    expected_insight: str,
    answer: str,
    no_data_is_valid: bool = False,
    region: str = DEFAULT_EVAL_REGION,
) -> dict:
    """Use an LLM to judge the answer. Returns ``{verdict, reason}``."""
    if no_data_is_valid and _answer_says_no_data(answer):
        return {
            "verdict": "YES",
            "reason": (
                "The agent correctly identified that no data exists for this "
                "query — this is the expected outcome for an empty table."
            ),
        }

    no_data_ctx = ""
    if no_data_is_valid:
        no_data_ctx = (
            "SPECIAL NOTE: For this question, 'no data found' is a VALID and "
            "CORRECT answer. The underlying table(s) may be empty. If the answer "
            "clearly states there is no data and handles the situation gracefully, "
            "it should be evaluated as YES."
        )

    system_prompt = EVALUATOR_SYSTEM_PROMPT.format(no_data_context=no_data_ctx)

    bedrock = boto3.client("bedrock-runtime", region_name=region)

    user_prompt = (
        f"QUESTION:\n{question}\n\n"
        f"EXPECTED INSIGHT:\n{expected_insight}\n\n"
        f"ACTUAL ANSWER:\n{answer}\n\n"
        "Evaluate the actual answer against the question and expected insight."
    )

    response = bedrock.converse(
        modelId=EVALUATOR_MODEL_ID,
        system=[{"text": system_prompt}],
        messages=[{"role": "user", "content": [{"text": user_prompt}]}],
        inferenceConfig={"maxTokens": 300, "temperature": 0.0},
    )

    raw = response["output"]["message"]["content"][0]["text"].strip()
    verdict = "UNKNOWN"
    reason = raw
    for line in raw.splitlines():
        upper = line.strip().upper()
        if upper.startswith("VERDICT:"):
            verdict = line.split(":", 1)[1].strip().upper()
        elif upper.startswith("REASON:"):
            reason = line.split(":", 1)[1].strip()
    return {"verdict": verdict, "reason": reason}


# ---------------------------------------------------------------------------
# Results persistence
# ---------------------------------------------------------------------------


def load_completed_pairs(path: Path) -> set[tuple[int, str]]:
    """Return set of ``(question_id, driver_id)`` pairs already evaluated."""
    pairs: set[tuple[int, str]] = set()
    if not path.exists():
        return pairs
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                pairs.add((rec["id"], rec.get("driver_id", "fleet")))
            except (json.JSONDecodeError, KeyError):
                continue
    return pairs


def append_result(record: dict, path: Path) -> None:
    """Append a single result record to the JSONL file."""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_all_results(path: Path) -> list[dict]:
    """Load every result record from the JSONL file."""
    results: list[dict] = []
    if not path.exists():
        return results
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                results.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return results


# ---------------------------------------------------------------------------
# Summary generation
# ---------------------------------------------------------------------------


def _verdict_counts(items: list[dict]) -> dict[str, int]:
    """Count YES / PARTIAL / NO / UNKNOWN verdicts."""
    counts = {"YES": 0, "PARTIAL": 0, "NO": 0, "UNKNOWN": 0}
    for r in items:
        v = r.get("verdict", "UNKNOWN").upper()
        if v in counts:
            counts[v] += 1
        else:
            counts["UNKNOWN"] += 1
    return counts


def generate_summary(results: list[dict], path: Path) -> str:
    """Generate a Markdown summary grouped by category and by driver."""
    total = len(results)
    if total == 0:
        return "No results to summarise."

    vc = _verdict_counts(results)
    pct = (vc["YES"] / total) * 100 if total else 0

    categories: dict[str, list[dict]] = {}
    drivers: dict[str, list[dict]] = {}
    for r in results:
        categories.setdefault(r.get("category", "unknown"), []).append(r)
        drivers.setdefault(r.get("driver_id", "fleet"), []).append(r)

    lines = [
        "# VCOMM Fleet Safety -- Validation Results",
        "",
        f"**Run date:** {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}",
        "",
        "## Overall",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Total evaluations | {total} |",
        f"| YES | {vc['YES']} ({pct:.0f}%) |",
        f"| PARTIAL | {vc['PARTIAL']} |",
        f"| NO | {vc['NO']} |",
        f"| UNKNOWN | {vc['UNKNOWN']} |",
        "",
        "## By Category",
        "",
    ]

    for cat in sorted(categories):
        items = categories[cat]
        cc = _verdict_counts(items)
        lines.append(f"### {cat}  ({cc['YES']}/{len(items)} YES)")
        lines.append("")
        lines.append("| ID | Driver | Question | Verdict | Reason |")
        lines.append("|----|--------|----------|---------|--------|")
        for r in sorted(items, key=lambda x: (x.get("id", 0), x.get("driver_id", ""))):
            q = r.get("resolved_question", r.get("question", "")).replace("|", "\\|")
            did = r.get("driver_id", "fleet")
            v = r.get("verdict", "")
            reason = r.get("reason", "").replace("|", "\\|")
            lines.append(f"| {r.get('id', '')} | {did} | {q} | {v} | {reason} |")
        lines.append("")

    lines.append("## By Driver")
    lines.append("")
    for did in sorted(drivers):
        items = drivers[did]
        dc = _verdict_counts(items)
        label = f"Driver {did}" if did != "fleet" else "Fleet-wide (no specific driver)"
        lines.append(f"### {label}  ({dc['YES']}/{len(items)} YES)")
        lines.append("")
        lines.append("| ID | Category | Verdict | Reason |")
        lines.append("|----|----------|---------|--------|")
        for r in sorted(items, key=lambda x: x.get("id", 0)):
            cat = r.get("category", "")
            v = r.get("verdict", "")
            reason = r.get("reason", "").replace("|", "\\|")
            lines.append(f"| {r.get('id', '')} | {cat} | {v} | {reason} |")
        lines.append("")

    md = "\n".join(lines)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(md)
    logger.info("Summary written to %s", path)
    return md


# ---------------------------------------------------------------------------
# Main validation loop
# ---------------------------------------------------------------------------


def run_validation(
    expanded: list[dict],
    runtime_arn: str,
    tenant_id: str,
    delay: int,
    eval_region: str,
    results_path: Path,
) -> list[dict]:
    """Run the full validation loop, returning result records."""
    client = boto3.client(
        "bedrock-agentcore",
        region_name=eval_region,
        config=BotoConfig(read_timeout=600, retries={"max_attempts": 0}),
    )
    completed = load_completed_pairs(results_path)

    to_run = [
        q for q in expanded
        if (q["id"], q["driver_id"]) not in completed
    ]

    logger.info(
        "Evaluations: %d expanded, %d already done, %d to run",
        len(expanded),
        len(completed),
        len(to_run),
    )

    results: list[dict] = []
    for idx, q in enumerate(to_run, 1):
        qid = q["id"]
        did = q["driver_id"]
        question_text = q["resolved_question"]
        import uuid
        session_id = f"val-q{qid}-d{did}-{uuid.uuid4().hex}"

        logger.info(
            "[%d/%d] Q%d (driver=%s): %s",
            idx, len(to_run), qid, did, question_text,
        )

        tool_trace: list[dict] = []
        try:
            response_dict = send_question(
                client=client,
                runtime_arn=runtime_arn,
                question=question_text,
                tenant_id=tenant_id,
                session_id=session_id,
            )
            answer = response_dict.get("result", "")
            tool_trace = response_dict.get("tool_trace", [])
        except Exception:
            logger.exception("Failed to get answer for Q%d (driver=%s)", qid, did)
            answer = "[ERROR] Failed to invoke runtime."

        if tool_trace:
            logger.info(
                "  Tool trace for Q%d (driver=%s): %s",
                qid, did,
                json.dumps(tool_trace, default=str),
            )

        try:
            evaluation = evaluate_answer(
                question=question_text,
                expected_insight=q.get("expected_insight", ""),
                answer=answer,
                no_data_is_valid=q.get("no_data_is_valid", False),
                region=eval_region,
            )
        except Exception:
            logger.exception("Failed to evaluate Q%d (driver=%s)", qid, did)
            evaluation = {"verdict": "UNKNOWN", "reason": "Evaluator invocation failed."}

        record = {
            "id": qid,
            "driver_id": did,
            "question": q["question"],
            "resolved_question": question_text,
            "category": q.get("category", ""),
            "expected_insight": q.get("expected_insight", ""),
            "no_data_is_valid": q.get("no_data_is_valid", False),
            "data_window": q.get("data_window", ""),
            "answer": answer,
            "tool_trace": tool_trace,
            "verdict": evaluation["verdict"],
            "reason": evaluation["reason"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        append_result(record, results_path)
        results.append(record)
        logger.info("  -> %s: %s", evaluation["verdict"], evaluation["reason"])

        if idx < len(to_run):
            logger.info("  Waiting %ds before next question…", delay)
            time.sleep(delay)

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="VCOMM Fleet Safety Analytics -- Validation Harness",
    )
    parser.add_argument(
        "--questions", type=Path, default=QUESTIONS_PATH,
        help="Path to questions.json",
    )
    parser.add_argument(
        "--runtime-arn", default=AGENTCORE_RUNTIME_ARN,
        help="AgentCore Runtime ARN",
    )
    parser.add_argument(
        "--tenant-id", default=DEFAULT_TENANT_ID,
        help="Tenant ID for the runtime invocation",
    )
    parser.add_argument(
        "--delay", type=int, default=DEFAULT_DELAY,
        help="Seconds between questions (default: %(default)s)",
    )
    parser.add_argument(
        "--eval-region", default=DEFAULT_EVAL_REGION,
        help="AWS region for the evaluator model",
    )
    parser.add_argument(
        "--ids", type=str, default=None,
        help="Comma-separated question IDs to run (e.g. '1,5,12')",
    )
    parser.add_argument(
        "--drivers", type=str, default=None,
        help="Comma-separated driver IDs to use (overrides built-in list)",
    )
    parser.add_argument(
        "--summary-only", action="store_true",
        help="Skip execution; just regenerate the summary from existing results",
    )
    parser.add_argument(
        "--results", type=Path, default=RESULTS_PATH,
        help="Path to results JSONL file",
    )
    parser.add_argument(
        "--summary", type=Path, default=SUMMARY_PATH,
        help="Path to write the Markdown summary",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
    )

    results_path: Path = args.results
    summary_path: Path = args.summary

    if args.summary_only:
        all_results = load_all_results(results_path)
        md = generate_summary(all_results, summary_path)
        sys.stdout.buffer.write(md.encode("utf-8", errors="replace"))
        sys.stdout.buffer.write(b"\n")
        return

    # Fresh start: delete old results
    if results_path.exists():
        results_path.unlink()
        logger.info("Deleted old results file: %s", results_path)

    questions = json.loads(args.questions.read_text(encoding="utf-8"))

    ids_filter: list[int] | None = None
    if args.ids:
        ids_filter = [int(x) for x in args.ids.split(",")]
        questions = [q for q in questions if q["id"] in ids_filter]

    driver_pool = get_driver_pool(args.drivers)
    logger.info("Driver pool: %d drivers — %s", len(driver_pool), ", ".join(driver_pool[:5]) + "…")

    expanded = expand_questions(questions, driver_pool)
    logger.info("Expanded %d questions -> %d evaluations", len(questions), len(expanded))

    new_results = run_validation(
        expanded=expanded,
        runtime_arn=args.runtime_arn,
        tenant_id=args.tenant_id,
        delay=args.delay,
        eval_region=args.eval_region,
        results_path=results_path,
    )

    all_results = load_all_results(results_path)
    md = generate_summary(all_results, summary_path)

    sys.stdout.buffer.write(b"\n" + b"=" * 60 + b"\n")
    sys.stdout.buffer.write(md.encode("utf-8", errors="replace"))
    sys.stdout.buffer.write(b"\n" + b"=" * 60 + b"\n")
    logger.info(
        "Done. %d new evaluations. Total: %d",
        len(new_results), len(all_results),
    )


if __name__ == "__main__":
    main()
