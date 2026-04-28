"""Stage 1 Investigation: Deep schema analysis via Athena queries.

Produces a structured JSON report with:
- Per-table data windows (min/max timestamps)
- Per-table row counts
- drive_UUID coverage per table
- Column presence analysis
- Geographic coordinate column analysis
- Vehicle_ID type analysis
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
logger = logging.getLogger("investigate")

ATHENA_DATABASE = os.environ.get("ATHENA_DATABASE", "vcomm_analytics")
ATHENA_WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "vcomm-analytics")
ATHENA_REGION = os.environ.get("ATHENA_REGION", "us-east-1")

VIOLATION_TABLES = [
    "red_light_violations",
    "dangerous_approach_violations",
    "over_speeding_violations",
    "stop_sign_violations",
    "harsh_turn_violations",
    "line_passing_violations",
    "curve_speeding_violations",
    "no_entry_violations",
    "no_left_turn_violations",
    "no_right_turn_violations",
    "no_left_uturn_violations",
    "no_right_uturn_violations",
    "harsh_braking_violations",
]

ALL_TABLES = VIOLATION_TABLES + ["drive_agg"]


def run_query(client, sql: str, label: str) -> list[dict[str, str]]:
    logger.info("Running: %s", label)
    logger.info("  SQL: %s", sql[:200])
    t0 = time.time()

    resp = client.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": ATHENA_DATABASE},
        WorkGroup=ATHENA_WORKGROUP,
    )
    qid = resp["QueryExecutionId"]

    for _ in range(240):
        status = client.get_query_execution(QueryExecutionId=qid)
        state = status["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            reason = status["QueryExecution"]["Status"].get("StateChangeReason", "unknown")
            logger.error("  FAILED: %s", reason)
            return []
        time.sleep(0.5)
    else:
        logger.error("  TIMEOUT after 120s")
        return []

    scanned = status["QueryExecution"].get("Statistics", {}).get("DataScannedInBytes", 0)
    elapsed = time.time() - t0
    logger.info("  Completed in %.1fs, scanned %d bytes", elapsed, scanned)

    rows: list[dict[str, str]] = []
    next_token = None
    header = None
    while True:
        kwargs = {"QueryExecutionId": qid, "MaxResults": 1000}
        if next_token:
            kwargs["NextToken"] = next_token
        result = client.get_query_results(**kwargs)
        result_rows = result["ResultSet"]["Rows"]
        if header is None and result_rows:
            header = [col.get("VarCharValue", f"col_{i}") for i, col in enumerate(result_rows[0]["Data"])]
            data_rows = result_rows[1:]
        else:
            data_rows = result_rows
        for row in data_rows:
            values = [col.get("VarCharValue", "") for col in row["Data"]]
            rows.append(dict(zip(header, values)))
        next_token = result.get("NextToken")
        if not next_token:
            break

    logger.info("  Returned %d rows", len(rows))
    return rows


def investigate_data_windows(client) -> dict:
    """Get min/max timestamps and row counts per violation type."""
    rows = run_query(
        client,
        "SELECT violation_type, COUNT(*) AS cnt, "
        "MIN(ts) AS min_ts, MAX(ts) AS max_ts, "
        "COUNT(DISTINCT driver) AS unique_drivers "
        "FROM all_violations GROUP BY violation_type ORDER BY cnt DESC",
        "Data windows per violation type",
    )
    result = {}
    for r in rows:
        min_ts = int(float(r.get("min_ts", "0") or "0"))
        max_ts = int(float(r.get("max_ts", "0") or "0"))
        result[r["violation_type"]] = {
            "count": int(float(r.get("cnt", "0") or "0")),
            "min_ts": min_ts,
            "max_ts": max_ts,
            "min_date": datetime.fromtimestamp(min_ts, tz=timezone.utc).strftime("%Y-%m-%d") if min_ts else None,
            "max_date": datetime.fromtimestamp(max_ts, tz=timezone.utc).strftime("%Y-%m-%d") if max_ts else None,
            "unique_drivers": int(float(r.get("unique_drivers", "0") or "0")),
        }
    return result


def investigate_drive_uuid_coverage(client) -> dict:
    """Check drive_UUID presence per violation type."""
    rows = run_query(
        client,
        "SELECT violation_type, "
        "COUNT(*) AS total, "
        "COUNT(drive_uuid) AS with_drive_uuid, "
        "ROUND(100.0 * COUNT(drive_uuid) / COUNT(*), 1) AS pct_coverage "
        "FROM all_violations GROUP BY violation_type ORDER BY total DESC",
        "drive_UUID coverage per violation type",
    )
    result = {}
    for r in rows:
        total = int(float(r.get("total", "0") or "0"))
        with_uuid = int(float(r.get("with_drive_uuid", "0") or "0"))
        result[r["violation_type"]] = {
            "total": total,
            "with_drive_uuid": with_uuid,
            "pct_coverage": round(100.0 * with_uuid / total, 1) if total > 0 else 0,
        }
    return result


def investigate_coordinate_columns(client) -> dict:
    """Check lat/long vs x_coords/y_coords presence per table."""
    results = {}
    for table in VIOLATION_TABLES:
        rows = run_query(
            client,
            f"SELECT COUNT(*) AS total, "
            f"COUNT(lat) AS has_lat, "
            f"COUNT(lon) AS has_lon "
            f"FROM all_violations WHERE violation_type = '{table}'",
            f"Coordinate columns for {table}",
        )
        if rows:
            r = rows[0]
            total = int(float(r.get("total", "0") or "0"))
            has_lat = int(float(r.get("has_lat", "0") or "0"))
            has_lon = int(float(r.get("has_lon", "0") or "0"))
            results[table] = {
                "total": total,
                "has_lat_lon_in_view": has_lat,
                "pct_geocoded": round(100.0 * has_lat / total, 1) if total > 0 else 0,
            }
    return results


def investigate_drive_agg_stats(client) -> dict:
    """Get drive_agg basic stats."""
    rows = run_query(
        client,
        "SELECT COUNT(*) AS total, "
        "COUNT(DISTINCT driver) AS unique_drivers, "
        "COUNT(DISTINCT vehicle_id) AS unique_vehicles, "
        "COUNT(DISTINCT drive_uuid) AS unique_trips, "
        "MIN(ts) AS min_ts, MAX(ts) AS max_ts "
        "FROM drive_agg",
        "drive_agg overview",
    )
    if not rows:
        return {"error": "no data or table not available"}
    r = rows[0]
    min_ts = int(float(r.get("min_ts", "0") or "0"))
    max_ts = int(float(r.get("max_ts", "0") or "0"))
    return {
        "total_rows": int(float(r.get("total", "0") or "0")),
        "unique_drivers": int(float(r.get("unique_drivers", "0") or "0")),
        "unique_vehicles": int(float(r.get("unique_vehicles", "0") or "0")),
        "unique_trips": int(float(r.get("unique_trips", "0") or "0")),
        "min_ts": min_ts,
        "max_ts": max_ts,
        "min_date": datetime.fromtimestamp(min_ts, tz=timezone.utc).strftime("%Y-%m-%d") if min_ts else None,
        "max_date": datetime.fromtimestamp(max_ts, tz=timezone.utc).strftime("%Y-%m-%d") if max_ts else None,
    }


def investigate_drive_agg_trip_summary(client) -> dict:
    """Get trip-level stats from drive_agg (total_time, total_distance distribution)."""
    rows = run_query(
        client,
        "SELECT driver, drive_uuid, "
        "COUNT(*) AS seconds_in_trip, "
        "MAX(total_time) AS total_time, "
        "MAX(total_distance) AS total_distance, "
        "AVG(avg_driver_score) AS avg_score "
        "FROM drive_agg "
        "WHERE drive_uuid IS NOT NULL "
        "GROUP BY driver, drive_uuid "
        "ORDER BY seconds_in_trip DESC "
        "LIMIT 20",
        "Top 20 longest trips from drive_agg",
    )
    return {"sample_trips": rows}


def investigate_all_violations_totals(client) -> dict:
    """Total violations across all types - the baseline truth."""
    rows = run_query(
        client,
        "SELECT COUNT(*) AS total, COUNT(DISTINCT driver) AS drivers "
        "FROM all_violations",
        "All violations total",
    )
    if rows:
        return {
            "total_violations": int(float(rows[0].get("total", "0") or "0")),
            "unique_drivers": int(float(rows[0].get("drivers", "0") or "0")),
        }
    return {}


def main():
    profile = os.getenv("AWS_PROFILE", "corp-ai-sandbox-devops")
    session = boto3.Session(profile_name=profile, region_name=ATHENA_REGION)
    client = session.client("athena", region_name=ATHENA_REGION)

    report = {
        "investigation_timestamp": datetime.now(timezone.utc).isoformat(),
        "athena_database": ATHENA_DATABASE,
        "athena_workgroup": ATHENA_WORKGROUP,
    }

    logger.info("=" * 60)
    logger.info("STAGE 1: Deep Schema Investigation via Athena")
    logger.info("=" * 60)

    report["all_violations_totals"] = investigate_all_violations_totals(client)
    report["data_windows"] = investigate_data_windows(client)
    report["drive_uuid_coverage"] = investigate_drive_uuid_coverage(client)
    report["coordinate_coverage"] = investigate_coordinate_columns(client)
    report["drive_agg_stats"] = investigate_drive_agg_stats(client)
    report["drive_agg_trip_sample"] = investigate_drive_agg_trip_summary(client)

    output_path = Path(__file__).parent / "investigation_report.json"
    output_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    logger.info("Report written to %s", output_path)

    logger.info("=" * 60)
    logger.info("SUMMARY")
    logger.info("=" * 60)
    logger.info("Total violations: %s", report["all_violations_totals"])
    logger.info("Tables with data:")
    for vtype, info in sorted(report["data_windows"].items(), key=lambda x: -x[1]["count"]):
        logger.info(
            "  %s: %d rows, %s to %s, %d drivers",
            vtype, info["count"], info["min_date"], info["max_date"], info["unique_drivers"],
        )


if __name__ == "__main__":
    main()
