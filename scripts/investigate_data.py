"""Phase 0: Ground-truth data investigation -- DynamoDB vs Athena.

Produces a structured report comparing every table across both stores:
- Item counts, driver counts, timestamp ranges
- Temporal coverage matrix (month x violation type)
- DDB-Athena drift detection
- Schema consistency

Usage:
    .venv\\Scripts\\python scripts\\investigate_data.py
    .venv\\Scripts\\python scripts\\investigate_data.py --skip-ddb   # Athena-only (fast)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agentcore-be", "src"))

import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s")
logger = logging.getLogger("investigate")
logging.getLogger("botocore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

ATHENA_REGION = os.environ.get("ATHENA_REGION", "us-east-1")
ATHENA_DATABASE = os.environ.get("ATHENA_DATABASE", "vcomm_analytics")
ATHENA_WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "vcomm-analytics")

DATA_ACCOUNT_ROLE = "arn:aws:iam::610019588209:role/role-vcomm-dynamodb-cross-account-read"
DATA_REGION = "us-east-1"

DDB_TABLES = [
    "FC_Vehicle_red_light_agg",
    "FC_Vehicle_drive_agg",
    "FC_Vehicle_dangerous_app_agg",
    "FC_Vehicle_over_speeding_agg",
    "FC_Vehicle_stop_sign_agg",
    "FC_Harsh_turn_maneuvers_agg",
    "FC_Line_passing_agg",
    "FC_Vehicle_Curve_speeding_agg",
    "FC_Vehicle_No_entry_Signs_violation_detection_agg",
    "FC_Vehicle_No_Left_Turn_violation_detection_agg",
    "FC_Vehicle_No_Right_Turn_violation_detection_agg",
    "FC_Vehicle_No_Left_UTurn_violation_detection_agg",
    "FC_Vehicle_No_Right_UTurn_violation_detection_agg",
    "FC_Harsh_braking_agg",
]

DDB_TO_ATHENA = {
    "FC_Vehicle_red_light_agg": "red_light_violations",
    "FC_Vehicle_dangerous_app_agg": "dangerous_approach_violations",
    "FC_Vehicle_over_speeding_agg": "over_speeding_violations",
    "FC_Vehicle_stop_sign_agg": "stop_sign_violations",
    "FC_Harsh_turn_maneuvers_agg": "harsh_turn_violations",
    "FC_Line_passing_agg": "line_passing_violations",
    "FC_Vehicle_Curve_speeding_agg": "curve_speeding_violations",
    "FC_Vehicle_No_entry_Signs_violation_detection_agg": "no_entry_violations",
    "FC_Vehicle_No_Left_Turn_violation_detection_agg": "no_left_turn_violations",
    "FC_Vehicle_No_Right_Turn_violation_detection_agg": "no_right_turn_violations",
    "FC_Vehicle_No_Left_UTurn_violation_detection_agg": "no_left_uturn_violations",
    "FC_Vehicle_No_Right_UTurn_violation_detection_agg": "no_right_uturn_violations",
    "FC_Harsh_braking_agg": "harsh_braking_violations",
    "FC_Vehicle_drive_agg": "drive_agg",
}

VIOLATION_DDB_TABLES = [t for t in DDB_TABLES if t != "FC_Vehicle_drive_agg"]

MONTHS = [
    "2024-12", "2025-01", "2025-02", "2025-03", "2025-04", "2025-05",
    "2025-06", "2025-07", "2025-08", "2025-09", "2025-10", "2025-11",
    "2025-12", "2026-01", "2026-02", "2026-03",
]


def _ts(dt_str: str) -> int:
    return int(datetime.strptime(dt_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def _ts_to_date(ts: int) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# DynamoDB helpers
# ---------------------------------------------------------------------------

def get_ddb_resource():
    sts = boto3.client("sts")
    creds = sts.assume_role(
        RoleArn=DATA_ACCOUNT_ROLE, RoleSessionName="vcomm-investigate"
    )["Credentials"]
    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=DATA_REGION,
    )
    return session.resource("dynamodb")


def ddb_table_item_count(ddb, table_name: str) -> int:
    table = ddb.Table(table_name)
    table.load()
    return table.item_count


def ddb_table_stats(ddb, table_name: str, sample_limit: int = 0) -> dict:
    """Get item count from table metadata. For small tables, do a full
    scan to get exact driver count and timestamp range."""
    table = ddb.Table(table_name)
    table.load()
    item_count = table.item_count

    result: dict[str, Any] = {"item_count": item_count}

    if table_name == "FC_Vehicle_drive_agg":
        logger.info("  %s: %d items (skipping full scan -- too large)", table_name, item_count)
        return result

    if item_count == 0:
        result.update({"drivers": 0, "min_ts": None, "max_ts": None})
        return result

    logger.info("  Scanning %s (%d items) for driver/ts stats...", table_name, item_count)
    drivers: set[str] = set()
    min_ts, max_ts = float("inf"), 0
    kwargs: dict[str, Any] = {"ProjectionExpression": "driver, ts", "Limit": 5000}
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            d = str(item.get("driver", ""))
            if d:
                drivers.add(d)
            ts = int(item.get("ts", 0))
            if ts:
                min_ts = min(min_ts, ts)
                max_ts = max(max_ts, ts)
        last_key = resp.get("LastEvaluatedKey")
        if last_key is None:
            break
        kwargs["ExclusiveStartKey"] = last_key

    result.update({
        "drivers": len(drivers),
        "driver_ids": sorted(drivers),
        "min_ts": int(min_ts) if min_ts != float("inf") else None,
        "max_ts": int(max_ts) if max_ts else None,
        "min_date": _ts_to_date(int(min_ts)) if min_ts != float("inf") else None,
        "max_date": _ts_to_date(int(max_ts)) if max_ts else None,
    })
    return result


# ---------------------------------------------------------------------------
# Athena helpers
# ---------------------------------------------------------------------------

_athena_client = None


def get_athena():
    global _athena_client
    if _athena_client is None:
        _athena_client = boto3.client("athena", region_name=ATHENA_REGION)
    return _athena_client


def athena_query(sql: str, label: str = "") -> list[dict[str, str]]:
    client = get_athena()
    if label:
        logger.info("  Athena: %s", label)
    t0 = time.time()
    resp = client.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": ATHENA_DATABASE},
        WorkGroup=ATHENA_WORKGROUP,
    )
    qid = resp["QueryExecutionId"]
    for _ in range(240):
        st = client.get_query_execution(QueryExecutionId=qid)
        state = st["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            reason = st["QueryExecution"]["Status"].get("StateChangeReason", "?")
            logger.error("  Athena FAILED: %s", reason)
            return []
        time.sleep(0.5)
    else:
        logger.error("  Athena timeout for: %s", label or sql[:80])
        return []

    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    token = None
    while True:
        kw: dict[str, Any] = {"QueryExecutionId": qid, "MaxResults": 1000}
        if token:
            kw["NextToken"] = token
        res = client.get_query_results(**kw)
        rr = res["ResultSet"]["Rows"]
        if header is None and rr:
            header = [c.get("VarCharValue", f"c{i}") for i, c in enumerate(rr[0]["Data"])]
            rr = rr[1:]
        for row in rr:
            vals = [c.get("VarCharValue", "") for c in row["Data"]]
            rows.append(dict(zip(header, vals)))
        token = res.get("NextToken")
        if not token:
            break

    elapsed = time.time() - t0
    logger.info("    -> %d rows in %.1fs", len(rows), elapsed)
    return rows


def _safe_int(val: str | None) -> int:
    if not val:
        return 0
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return 0


def athena_table_stats(athena_name: str) -> dict:
    """Get count, driver count, and timestamp range from an Athena table."""
    if athena_name == "drive_agg":
        sql = (
            f"SELECT COUNT(*) AS cnt, COUNT(DISTINCT driver) AS drivers, "
            f"MIN(ts) AS min_ts, MAX(ts) AS max_ts "
            f"FROM {athena_name}"
        )
    else:
        sql = (
            f"SELECT COUNT(*) AS cnt, COUNT(DISTINCT driver) AS drivers, "
            f"MIN(ts) AS min_ts, MAX(ts) AS max_ts "
            f"FROM {athena_name}"
        )
    rows = athena_query(sql, f"{athena_name} stats")
    if not rows:
        return {"item_count": 0, "drivers": 0, "min_ts": None, "max_ts": None}
    r = rows[0]
    min_ts = _safe_int(r.get("min_ts"))
    max_ts = _safe_int(r.get("max_ts"))
    return {
        "item_count": _safe_int(r.get("cnt")),
        "drivers": _safe_int(r.get("drivers")),
        "min_ts": min_ts or None,
        "max_ts": max_ts or None,
        "min_date": _ts_to_date(min_ts) if min_ts else None,
        "max_date": _ts_to_date(max_ts) if max_ts else None,
    }


def athena_driver_ids(athena_name: str) -> set[str]:
    rows = athena_query(
        f"SELECT DISTINCT driver FROM {athena_name}",
        f"{athena_name} driver IDs",
    )
    return {r["driver"] for r in rows if r.get("driver")}


# ---------------------------------------------------------------------------
# Investigation steps
# ---------------------------------------------------------------------------

def investigate_per_table(ddb, skip_ddb: bool) -> dict[str, dict]:
    """Compare each DDB table to its Athena counterpart."""
    logger.info("=" * 60)
    logger.info("STEP 1: Per-table DDB vs Athena comparison")
    logger.info("=" * 60)

    results: dict[str, dict] = {}
    for ddb_name in DDB_TABLES:
        athena_name = DDB_TO_ATHENA[ddb_name]
        logger.info("Table: %s -> %s", ddb_name, athena_name)

        ath = athena_table_stats(athena_name)

        ddb_stats: dict[str, Any] = {}
        if not skip_ddb:
            ddb_stats = ddb_table_stats(ddb, ddb_name)

        ddb_count = ddb_stats.get("item_count", 0)
        ath_count = ath.get("item_count", 0)

        if ddb_count > 0:
            gap_pct = round(100 * (1 - ath_count / ddb_count), 1)
        else:
            gap_pct = 0.0

        if gap_pct <= 0.1:
            status = "COMPLETE"
        elif gap_pct < 50:
            status = "PARTIAL"
        elif ath_count == 0 and ddb_count == 0:
            status = "EMPTY"
        elif ath_count == 0:
            status = "MISSING"
        else:
            status = "INCOMPLETE"

        entry = {
            "ddb_table": ddb_name,
            "athena_table": athena_name,
            "ddb_items": ddb_count,
            "athena_items": ath_count,
            "gap_pct": gap_pct,
            "status": status,
            "ddb_drivers": ddb_stats.get("drivers"),
            "athena_drivers": ath.get("drivers"),
            "ddb_min_date": ddb_stats.get("min_date"),
            "ddb_max_date": ddb_stats.get("max_date"),
            "athena_min_date": ath.get("min_date"),
            "athena_max_date": ath.get("max_date"),
        }

        if not skip_ddb and ddb_stats.get("driver_ids") and ath.get("drivers", 0) > 0:
            ath_drivers = athena_driver_ids(athena_name)
            ddb_drivers = set(ddb_stats.get("driver_ids", []))
            entry["drivers_only_in_ddb"] = sorted(ddb_drivers - ath_drivers)
            entry["drivers_only_in_athena"] = sorted(ath_drivers - ddb_drivers)

        results[ddb_name] = entry
        logger.info(
            "  %s: DDB=%d ATH=%d gap=%.1f%% status=%s",
            ddb_name, ddb_count, ath_count, gap_pct, status,
        )

    return results


def investigate_temporal_matrix() -> dict[str, dict[str, int]]:
    """Build a month x violation_type matrix from Athena all_violations."""
    logger.info("=" * 60)
    logger.info("STEP 2: Temporal coverage matrix (Athena)")
    logger.info("=" * 60)

    rows = athena_query(
        "SELECT violation_type, "
        "date_format(from_unixtime(ts), '%Y-%m') AS year_month, "
        "COUNT(*) AS cnt, "
        "COUNT(DISTINCT driver) AS drivers "
        "FROM all_violations "
        "GROUP BY violation_type, date_format(from_unixtime(ts), '%Y-%m') "
        "ORDER BY year_month, violation_type",
        "temporal matrix",
    )

    matrix: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(dict))
    for r in rows:
        vtype = r["violation_type"]
        ym = r["year_month"]
        matrix[ym][vtype] = {
            "count": _safe_int(r.get("cnt")),
            "drivers": _safe_int(r.get("drivers")),
        }

    flat: dict[str, dict[str, int]] = {}
    for ym in sorted(matrix.keys()):
        flat[ym] = {}
        for vtype, info in sorted(matrix[ym].items()):
            flat[ym][vtype] = info["count"]
    return flat


def investigate_drive_agg_athena() -> dict:
    """Detailed drive_agg investigation in Athena."""
    logger.info("=" * 60)
    logger.info("STEP 3: drive_agg deep investigation (Athena)")
    logger.info("=" * 60)

    stats = athena_table_stats("drive_agg")

    driver_rows = athena_query(
        "SELECT driver, COUNT(*) AS rows, "
        "MIN(ts) AS min_ts, MAX(ts) AS max_ts "
        "FROM drive_agg GROUP BY driver ORDER BY rows DESC",
        "drive_agg per-driver breakdown",
    )

    per_driver = {}
    for r in driver_rows:
        per_driver[r["driver"]] = {
            "rows": _safe_int(r["rows"]),
            "min_date": _ts_to_date(_safe_int(r.get("min_ts"))),
            "max_date": _ts_to_date(_safe_int(r.get("max_ts"))),
        }

    return {
        "total_rows": stats.get("item_count", 0),
        "total_drivers": stats.get("drivers", 0),
        "min_date": stats.get("min_date"),
        "max_date": stats.get("max_date"),
        "per_driver": per_driver,
    }


def investigate_all_violations_totals() -> dict:
    """Athena all_violations aggregate totals."""
    logger.info("=" * 60)
    logger.info("STEP 4: all_violations totals")
    logger.info("=" * 60)

    rows = athena_query(
        "SELECT COUNT(*) AS total, COUNT(DISTINCT driver) AS drivers FROM all_violations",
        "all_violations totals",
    )
    if rows:
        return {
            "total_violations": _safe_int(rows[0].get("total")),
            "unique_drivers": _safe_int(rows[0].get("drivers")),
        }
    return {}


def generate_findings(per_table: dict, temporal: dict, drive_agg: dict, totals: dict) -> list[str]:
    """Derive human-readable findings from the investigation data."""
    findings: list[str] = []

    for name, info in per_table.items():
        if info["status"] == "INCOMPLETE":
            findings.append(
                f"{name}: export is {info['gap_pct']}% incomplete "
                f"(DDB={info['ddb_items']}, Athena={info['athena_items']})"
            )
        elif info["status"] == "MISSING":
            findings.append(f"{name}: NOT exported to S3/Athena (DDB has {info['ddb_items']} items)")
        elif info["status"] == "EMPTY":
            findings.append(f"{name}: empty in both DDB and Athena")

    complete = [n for n, i in per_table.items() if i["status"] == "COMPLETE"]
    if complete:
        findings.append(f"{len(complete)} tables fully match between DDB and Athena")

    da = drive_agg
    if da.get("total_drivers", 0) < 10:
        findings.append(
            f"drive_agg in Athena has only {da.get('total_drivers', 0)} drivers "
            f"({da.get('total_rows', 0)} rows) -- fleet-level safety scores are unreliable"
        )

    for ym in sorted(temporal.keys()):
        types_present = list(temporal[ym].keys())
        if len(types_present) <= 2:
            findings.append(f"{ym}: only {len(types_present)} violation types have data ({', '.join(types_present)})")

    type_starts: dict[str, str] = {}
    for ym in sorted(temporal.keys()):
        for vtype in temporal[ym]:
            if vtype not in type_starts:
                type_starts[vtype] = ym
    for vtype, start in sorted(type_starts.items(), key=lambda x: x[1]):
        if start != min(temporal.keys()):
            findings.append(f"{vtype}: data starts {start} (not from beginning of dataset)")

    return findings


def generate_markdown(report: dict) -> str:
    """Generate a human-readable Markdown summary from the report."""
    lines = [
        "# Data Investigation Report",
        "",
        f"**Generated:** {report['timestamp']}",
        "",
        "## Summary",
        "",
    ]

    for f in report.get("findings", []):
        lines.append(f"- {f}")
    lines.append("")

    lines.append("## Per-Table Comparison (DDB vs Athena)")
    lines.append("")
    lines.append("| DDB Table | Athena Table | DDB Items | Athena Items | Gap % | Status |")
    lines.append("|-----------|-------------|----------:|------------:|------:|--------|")
    for name, info in report.get("per_table", {}).items():
        lines.append(
            f"| {name} | {info['athena_table']} | "
            f"{info.get('ddb_items', 'N/A'):,} | {info.get('athena_items', 0):,} | "
            f"{info.get('gap_pct', 0):.1f}% | {info['status']} |"
        )
    lines.append("")

    lines.append("## Temporal Coverage Matrix")
    lines.append("")
    tm = report.get("temporal_matrix", {})
    if tm:
        all_types = sorted({vt for ym_data in tm.values() for vt in ym_data})
        short = {t: t.replace("_violations", "").replace("_", " ")[:12] for t in all_types}
        header = "| Month | " + " | ".join(short[t] for t in all_types) + " |"
        sep = "|-------|" + "|".join("------:" for _ in all_types) + "|"
        lines.append(header)
        lines.append(sep)
        for ym in sorted(tm.keys()):
            cells = []
            for t in all_types:
                val = tm[ym].get(t, 0)
                cells.append(f"{val:,}" if val else "-")
            lines.append(f"| {ym} | " + " | ".join(cells) + " |")
    lines.append("")

    da = report.get("drive_agg_detail", {})
    if da:
        lines.append("## drive_agg Detail")
        lines.append("")
        lines.append(f"- **Total rows in Athena:** {da.get('total_rows', 0):,}")
        lines.append(f"- **Drivers in Athena:** {da.get('total_drivers', 0)}")
        lines.append(f"- **Date range:** {da.get('min_date')} to {da.get('max_date')}")
        lines.append("")
        if da.get("per_driver"):
            lines.append("| Driver | Rows | Min Date | Max Date |")
            lines.append("|--------|-----:|----------|----------|")
            for drv, info in sorted(da["per_driver"].items(), key=lambda x: -x[1]["rows"]):
                lines.append(f"| {drv} | {info['rows']:,} | {info.get('min_date', '-')} | {info.get('max_date', '-')} |")
        lines.append("")

    vt = report.get("all_violations_totals", {})
    if vt:
        lines.append("## all_violations Totals")
        lines.append("")
        lines.append(f"- **Total violations:** {vt.get('total_violations', 0):,}")
        lines.append(f"- **Unique drivers:** {vt.get('unique_drivers', 0)}")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="VCOMM Data Investigation")
    parser.add_argument("--skip-ddb", action="store_true", help="Skip DynamoDB queries (Athena-only)")
    args = parser.parse_args()

    logger.info("=" * 60)
    logger.info("VCOMM Data Investigation -- Ground Truth Report")
    logger.info("=" * 60)

    ddb = None
    if not args.skip_ddb:
        logger.info("Connecting to DynamoDB (cross-account)...")
        ddb = get_ddb_resource()
    else:
        logger.info("Skipping DynamoDB (--skip-ddb)")

    per_table = investigate_per_table(ddb, skip_ddb=args.skip_ddb)
    temporal_matrix = investigate_temporal_matrix()
    drive_agg_detail = investigate_drive_agg_athena()
    totals = investigate_all_violations_totals()
    findings = generate_findings(per_table, temporal_matrix, drive_agg_detail, totals)

    report = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "athena_database": ATHENA_DATABASE,
        "skip_ddb": args.skip_ddb,
        "findings": findings,
        "per_table": per_table,
        "temporal_matrix": temporal_matrix,
        "drive_agg_detail": drive_agg_detail,
        "all_violations_totals": totals,
    }

    out_dir = Path(__file__).parent
    json_path = out_dir / "data_investigation_report.json"
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    logger.info("JSON report: %s", json_path)

    md_path = out_dir / "data_investigation_report.md"
    md_path.write_text(generate_markdown(report), encoding="utf-8")
    logger.info("Markdown report: %s", md_path)

    logger.info("")
    logger.info("=" * 60)
    logger.info("FINDINGS")
    logger.info("=" * 60)
    for f in findings:
        logger.info("  - %s", f)


if __name__ == "__main__":
    main()
