"""One-off: recreate vcomm_analytics.drive_agg with total_distance / total_time
columns, then create fleet KPI CTAS tables.

Idempotent: drops/recreates drive_agg Glue table (data stays in S3); drops
fleet_monthly_kpi / fleet_weekday_kpi / fleet_hour_kpi / fleet_daily_kpi if
present and recreates them.

Usage:
    .venv/Scripts/python scripts/_apply_track_a_athena.py
"""
from __future__ import annotations

import logging
import sys
import time

import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
log = logging.getLogger("apply-track-a")

REGION = "us-east-1"
GLUE_DB = "vcomm_analytics"
WORKGROUP = "vcomm-analytics"
BUCKET = "vcomm-poc-analytics-610019588209"

DRIVE_AGG_COLUMNS = [
    {"Name": "ts", "Type": "bigint"},
    {"Name": "driver", "Type": "string"},
    {"Name": "vehicle_id", "Type": "string"},
    {"Name": "drive_uuid", "Type": "bigint"},
    {"Name": "avg_driver_score", "Type": "double"},
    {"Name": "lat", "Type": "double"},
    {"Name": "long", "Type": "double"},
    {"Name": "y_coords", "Type": "double"},
    {"Name": "x_coords", "Type": "double"},
    {"Name": "gps_ts", "Type": "string"},
    {"Name": "address", "Type": "string"},
    {"Name": "total", "Type": "bigint"},
    {"Name": "distance", "Type": "double"},
    {"Name": "speed_x", "Type": "double"},
    {"Name": "total_distance", "Type": "double"},
    {"Name": "total_time", "Type": "bigint"},
    {"Name": "time_diff", "Type": "double"},
    {"Name": "avg_driver_speed", "Type": "double"},
    {"Name": "speed", "Type": "double"},
    {"Name": "acc_x", "Type": "double"},
    {"Name": "acc_z", "Type": "double"},
    {"Name": "label", "Type": "bigint"},
    {"Name": "urban", "Type": "bigint"},
    {"Name": "point", "Type": "string"},
]


def recreate_drive_agg(glue) -> None:
    name = "drive_agg"
    s3_loc = f"s3://{BUCKET}/vcomm/drive_agg/FC_Vehicle_drive_agg/"
    try:
        glue.delete_table(DatabaseName=GLUE_DB, Name=name)
        log.info("Deleted existing %s", name)
    except glue.exceptions.EntityNotFoundException:
        log.info("%s not present (first create)", name)
    glue.create_table(
        DatabaseName=GLUE_DB,
        TableInput={
            "Name": name,
            "Description": "Aggregated driving sessions (NDJSON; total_distance/total_time included)",
            "StorageDescriptor": {
                "Columns": DRIVE_AGG_COLUMNS,
                "Location": s3_loc,
                "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
                "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
                "SerdeInfo": {
                    "SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
                    "Parameters": {
                        "ignore.malformed.json": "true",
                        "case.insensitive": "true",
                        "mapping.vehicle_id": "Vehicle_ID",
                        "mapping.drive_uuid": "drive_UUID",
                        "mapping.total_distance": "total_distance",
                        "mapping.total_time": "total_time",
                        "mapping.avg_driver_speed": "avg_driver_speed",
                    },
                },
            },
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"classification": "json"},
        },
    )
    log.info("Recreated Glue table %s -> %s", name, s3_loc)


def run_athena(athena, sql: str, label: str, timeout_sec: int = 600) -> dict:
    log.info("Athena: %s", label)
    resp = athena.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": GLUE_DB},
        WorkGroup=WORKGROUP,
    )
    qid = resp["QueryExecutionId"]
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        st = athena.get_query_execution(QueryExecutionId=qid)
        state = st["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            stats = st["QueryExecution"].get("Statistics", {})
            log.info("  -> SUCCEEDED  scanned=%s bytes  elapsed=%sms",
                     stats.get("DataScannedInBytes", 0),
                     stats.get("EngineExecutionTimeInMillis", 0))
            return st
        if state in ("FAILED", "CANCELLED"):
            reason = st["QueryExecution"]["Status"].get("StateChangeReason", "?")
            raise SystemExit(f"Athena {state} for {label}: {reason}")
        time.sleep(2)
    raise SystemExit(f"Athena timeout for {label}")


def fetch_one(athena, qid: str) -> list[dict[str, str]]:
    res = athena.get_query_results(QueryExecutionId=qid, MaxResults=10)
    rows = res["ResultSet"]["Rows"]
    if not rows:
        return []
    header = [c.get("VarCharValue", f"c{i}") for i, c in enumerate(rows[0]["Data"])]
    return [
        dict(zip(header, [c.get("VarCharValue", "") for c in r["Data"]]))
        for r in rows[1:]
    ]


def create_kpi_tables(athena) -> None:
    """Create CTAS KPI tables. Workgroup enforces output location — we let
    Athena store the result data wherever the workgroup is configured."""
    run_athena(athena, "DROP TABLE IF EXISTS fleet_monthly_kpi", "drop fleet_monthly_kpi")
    # Distance: SUM(distance)/1000. Duration: COUNT(*) (1 row = 1s); SUM(time_diff)
    # over-counts across telemetry gaps.
    run_athena(
        athena,
        """
CREATE TABLE fleet_monthly_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(from_unixtime(ts), '%Y-%m') AS year_month,
  CAST(COALESCE(SUM(TRY_CAST(distance AS DOUBLE)), 0) / 1000.0 AS DOUBLE) AS total_km,
  CAST(COUNT(*) AS BIGINT) AS total_seconds,
  CAST(COUNT(DISTINCT (driver, drive_uuid)) AS BIGINT) AS trips,
  CAST(COUNT(DISTINCT driver) AS BIGINT) AS active_drivers
FROM drive_agg
GROUP BY 1
""".strip(),
        "create fleet_monthly_kpi",
        timeout_sec=1500,
    )

    run_athena(athena, "DROP TABLE IF EXISTS fleet_weekday_kpi", "drop fleet_weekday_kpi")
    run_athena(
        athena,
        """
CREATE TABLE fleet_weekday_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(from_unixtime(ts), '%Y-%m') AS year_month,
  day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date)) AS dow_il,
  CAST(COUNT(*) AS BIGINT) AS violations
FROM all_violations
GROUP BY 1, 2
""".strip(),
        "create fleet_weekday_kpi",
        timeout_sec=600,
    )

    run_athena(athena, "DROP TABLE IF EXISTS fleet_hour_kpi", "drop fleet_hour_kpi")
    run_athena(
        athena,
        """
CREATE TABLE fleet_hour_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(from_unixtime(ts), '%Y-%m') AS year_month,
  CAST(hour(at_timezone(from_unixtime(ts), 'Asia/Jerusalem')) AS BIGINT) AS hour_il,
  CAST(COUNT(*) AS BIGINT) AS violations
FROM all_violations
GROUP BY 1, 2
""".strip(),
        "create fleet_hour_kpi",
        timeout_sec=600,
    )

    run_athena(athena, "DROP TABLE IF EXISTS fleet_daily_kpi", "drop fleet_daily_kpi")
    run_athena(
        athena,
        """
CREATE TABLE fleet_daily_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date), '%Y-%m-%d') AS d,
  violation_type,
  CAST(COUNT(*) AS BIGINT) AS cnt
FROM all_violations
GROUP BY 1, 2
""".strip(),
        "create fleet_daily_kpi",
        timeout_sec=600,
    )


def smoke_drive_agg(athena) -> None:
    log.info("Smoke: SELECT one row to confirm total_distance/total_time read")
    sql = (
        "SELECT driver, drive_uuid, total_distance, total_time, ts "
        "FROM drive_agg WHERE drive_uuid IS NOT NULL "
        "AND total_distance IS NOT NULL AND total_time IS NOT NULL LIMIT 3"
    )
    st = run_athena(athena, sql, "smoke drive_agg", timeout_sec=120)
    rows = fetch_one(athena, st["QueryExecution"]["QueryExecutionId"])
    for r in rows:
        log.info("  row: %s", r)


def main() -> int:
    sess = boto3.Session(profile_name="corp-ai-sandbox-devops", region_name=REGION)
    glue = sess.client("glue")
    athena = sess.client("athena")

    log.info("=== Recreate drive_agg with total_distance/total_time ===")
    recreate_drive_agg(glue)

    log.info("=== Smoke-test new drive_agg columns ===")
    smoke_drive_agg(athena)

    log.info("=== Create fleet KPI CTAS tables ===")
    create_kpi_tables(athena)

    log.info("=== DONE ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
