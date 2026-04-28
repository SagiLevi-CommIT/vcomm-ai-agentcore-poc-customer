"""Set up Glue database, Athena tables, and workgroup for VCOMM analytics.

Creates:
- Glue database: vcomm_analytics
- Glue tables: one per violation table + drive_agg + a unified violations view
- Athena workgroup: vcomm-analytics
- S3 location for query results

Usage:
    python scripts/setup_athena.py
"""
from __future__ import annotations

import json
import logging
import time

import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
logger = logging.getLogger("setup-athena")

APP_REGION = "us-east-1"
BUCKET = "vcomm-poc-analytics-095128162384"
GLUE_DB = "vcomm_analytics"
ATHENA_WORKGROUP = "vcomm-analytics"
RESULTS_PREFIX = "athena-results"

VIOLATION_TABLES = {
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
}

VIOLATION_COLUMNS = [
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
    {"Name": "geometry", "Type": "string"},
]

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
]


def create_glue_database(glue):
    try:
        glue.get_database(Name=GLUE_DB)
        logger.info("Glue database '%s' already exists", GLUE_DB)
    except glue.exceptions.EntityNotFoundException:
        glue.create_database(
            DatabaseInput={
                "Name": GLUE_DB,
                "Description": "VCOMM Fleet Safety Analytics - DynamoDB data exported to S3",
            }
        )
        logger.info("Created Glue database '%s'", GLUE_DB)


def create_violation_table(glue, ddb_table: str, athena_name: str):
    s3_location = f"s3://{BUCKET}/vcomm/violations/{ddb_table}/"
    try:
        glue.get_table(DatabaseName=GLUE_DB, Name=athena_name)
        glue.delete_table(DatabaseName=GLUE_DB, Name=athena_name)
        logger.info("  Deleted existing table %s (will recreate)", athena_name)
    except glue.exceptions.EntityNotFoundException:
        pass

    glue.create_table(
        DatabaseName=GLUE_DB,
        TableInput={
            "Name": athena_name,
            "Description": f"Violation data from {ddb_table}",
            "StorageDescriptor": {
                "Columns": VIOLATION_COLUMNS,
                "Location": s3_location,
                "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
                "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
                "SerdeInfo": {
                    "SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
                    "Parameters": {
                        "ignore.malformed.json": "true",
                        "case.insensitive": "true",
                        "mapping.vehicle_id": "Vehicle_ID",
                        "mapping.drive_uuid": "drive_UUID",
                    },
                },
            },
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"classification": "json"},
        },
    )
    logger.info("  Created Glue table: %s -> %s", athena_name, s3_location)


def create_drive_agg_table(glue):
    athena_name = "drive_agg"
    s3_location = f"s3://{BUCKET}/vcomm/drive_agg/FC_Vehicle_drive_agg/"
    try:
        glue.get_table(DatabaseName=GLUE_DB, Name=athena_name)
        glue.delete_table(DatabaseName=GLUE_DB, Name=athena_name)
        logger.info("  Deleted existing table %s (will recreate)", athena_name)
    except glue.exceptions.EntityNotFoundException:
        pass

    glue.create_table(
        DatabaseName=GLUE_DB,
        TableInput={
            "Name": athena_name,
            "Description": "Aggregated driving sessions from FC_Vehicle_drive_agg (20M items)",
            "StorageDescriptor": {
                "Columns": DRIVE_AGG_COLUMNS,
                "Location": s3_location,
                "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
                "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
                "SerdeInfo": {
                    "SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
                    "Parameters": {
                        "ignore.malformed.json": "true",
                        "case.insensitive": "true",
                        "mapping.vehicle_id": "Vehicle_ID",
                        "mapping.drive_uuid": "drive_UUID",
                    },
                },
            },
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"classification": "json"},
        },
    )
    logger.info("  Created Glue table: drive_agg")


def create_athena_workgroup(athena):
    try:
        athena.get_work_group(WorkGroup=ATHENA_WORKGROUP)
        logger.info("Athena workgroup '%s' already exists", ATHENA_WORKGROUP)
    except athena.exceptions.InvalidRequestException:
        athena.create_work_group(
            Name=ATHENA_WORKGROUP,
            Configuration={
                "ResultConfiguration": {
                    "OutputLocation": f"s3://{BUCKET}/{RESULTS_PREFIX}/",
                },
                "EnforceWorkGroupConfiguration": True,
                "PublishCloudWatchMetricsEnabled": False,
                "EngineVersion": {"SelectedEngineVersion": "Athena engine version 3"},
            },
            Description="VCOMM Fleet Safety Analytics queries",
        )
        logger.info("Created Athena workgroup '%s'", ATHENA_WORKGROUP)


def run_test_query(athena, sql: str, label: str) -> str:
    logger.info("Running test query: %s", label)
    resp = athena.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": GLUE_DB},
        WorkGroup=ATHENA_WORKGROUP,
    )
    qid = resp["QueryExecutionId"]

    for _ in range(60):
        status = athena.get_query_execution(QueryExecutionId=qid)
        state = status["QueryExecution"]["Status"]["State"]
        if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(1)

    if state != "SUCCEEDED":
        reason = status["QueryExecution"]["Status"].get("StateChangeReason", "unknown")
        logger.error("  Query %s FAILED: %s", label, reason)
        return f"FAILED: {reason}"

    results = athena.get_query_results(QueryExecutionId=qid)
    rows = results["ResultSet"]["Rows"]
    if len(rows) > 1:
        header = [c.get("VarCharValue", "") for c in rows[0]["Data"]]
        data = [c.get("VarCharValue", "") for c in rows[1]["Data"]]
        result = dict(zip(header, data))
        logger.info("  Result: %s", json.dumps(result))
        return json.dumps(result)
    return "No results"


def create_unified_violations_view(athena):
    """Create a view that UNIONs all violation tables with a violation_type column."""
    unions = []
    for ddb_table, athena_name in VIOLATION_TABLES.items():
        unions.append(
            f"SELECT ts, driver, vehicle_id, drive_uuid, avg_driver_score, "
            f"COALESCE(lat, y_coords) AS lat, COALESCE(long, x_coords) AS lon, "
            f"gps_ts, '{athena_name}' AS violation_type, "
            f"'{ddb_table}' AS source_table "
            f"FROM {athena_name}"
        )

    sql = f"CREATE OR REPLACE VIEW all_violations AS\n" + "\nUNION ALL\n".join(unions)

    logger.info("Creating unified violations view...")
    resp = athena.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": GLUE_DB},
        WorkGroup=ATHENA_WORKGROUP,
    )
    qid = resp["QueryExecutionId"]
    for _ in range(30):
        status = athena.get_query_execution(QueryExecutionId=qid)
        state = status["QueryExecution"]["Status"]["State"]
        if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(1)

    if state == "SUCCEEDED":
        logger.info("  Created view: all_violations")
    else:
        reason = status["QueryExecution"]["Status"].get("StateChangeReason", "unknown")
        logger.error("  Failed to create view: %s", reason)


def create_parquet_violation_table(glue, ddb_table: str, athena_name: str):
    """Create a Parquet-based partitioned Glue table for a violation type."""
    parquet_name = f"{athena_name}_pq"
    s3_location = f"s3://{BUCKET}/vcomm/violations_pq/{athena_name}/"
    try:
        glue.get_table(DatabaseName=GLUE_DB, Name=parquet_name)
        glue.delete_table(DatabaseName=GLUE_DB, Name=parquet_name)
        logger.info("  Deleted existing table %s (will recreate)", parquet_name)
    except glue.exceptions.EntityNotFoundException:
        pass

    glue.create_table(
        DatabaseName=GLUE_DB,
        TableInput={
            "Name": parquet_name,
            "Description": f"Parquet violation data from {ddb_table}",
            "StorageDescriptor": {
                "Columns": VIOLATION_COLUMNS,
                "Location": s3_location,
                "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
                "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
                "SerdeInfo": {
                    "SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
                },
            },
            "PartitionKeys": [{"Name": "year_month", "Type": "string"}],
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"classification": "parquet"},
        },
    )
    logger.info("  Created Parquet table: %s -> %s", parquet_name, s3_location)


def create_parquet_drive_agg_table(glue):
    """Create a Parquet-based partitioned Glue table for drive_agg."""
    parquet_name = "drive_agg_pq"
    s3_location = f"s3://{BUCKET}/vcomm/drive_agg_pq/FC_Vehicle_drive_agg/"
    try:
        glue.get_table(DatabaseName=GLUE_DB, Name=parquet_name)
        glue.delete_table(DatabaseName=GLUE_DB, Name=parquet_name)
        logger.info("  Deleted existing table %s (will recreate)", parquet_name)
    except glue.exceptions.EntityNotFoundException:
        pass

    glue.create_table(
        DatabaseName=GLUE_DB,
        TableInput={
            "Name": parquet_name,
            "Description": "Parquet driving sessions from FC_Vehicle_drive_agg",
            "StorageDescriptor": {
                "Columns": DRIVE_AGG_COLUMNS,
                "Location": s3_location,
                "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
                "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
                "SerdeInfo": {
                    "SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
                },
            },
            "PartitionKeys": [{"Name": "year_month", "Type": "string"}],
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"classification": "parquet"},
        },
    )
    logger.info("  Created Parquet table: drive_agg_pq")


def create_driver_monthly_summary(athena):
    """Create a pre-aggregated summary table for fast fleet safety queries.

    ~75 drivers x ~10 months = ~750 rows. Dramatically faster than scanning
    20M drive_agg rows for every fleet safety score request.
    """
    logger.info("Creating driver_monthly_summary (CTAS)...")
    sql = (
        "CREATE TABLE IF NOT EXISTS driver_monthly_summary "
        "WITH (format='PARQUET', write_compression='SNAPPY') AS "
        "SELECT "
        "  driver, "
        "  date_format(from_unixtime(ts), '%Y-%m') AS year_month, "
        "  AVG(avg_driver_score) AS avg_score, "
        "  MIN(avg_driver_score) AS min_score, "
        "  MAX(avg_driver_score) AS max_score, "
        "  COUNT(*) AS session_count, "
        "  COUNT(DISTINCT drive_uuid) AS trip_count "
        "FROM drive_agg "
        "WHERE avg_driver_score IS NOT NULL "
        "GROUP BY driver, date_format(from_unixtime(ts), '%Y-%m')"
    )
    result = run_test_query(athena, sql, "create driver_monthly_summary")
    return result


def repair_parquet_partitions(athena):
    """Run MSCK REPAIR TABLE to discover partitions for Parquet tables."""
    for _, athena_name in VIOLATION_TABLES.items():
        pq_name = f"{athena_name}_pq"
        run_test_query(athena, f"MSCK REPAIR TABLE {pq_name}", f"repair {pq_name}")
    run_test_query(athena, "MSCK REPAIR TABLE drive_agg_pq", "repair drive_agg_pq")


def create_unified_violations_view_pq(athena):
    """UNION ALL Parquet violation tables into ``all_violations_pq`` (partition-pruned queries)."""
    unions = []
    for _ddb_table, athena_name in VIOLATION_TABLES.items():
        pq = f"{athena_name}_pq"
        unions.append(
            f"SELECT ts, driver, vehicle_id, drive_uuid, avg_driver_score, "
            f"COALESCE(lat, y_coords) AS lat, COALESCE(long, x_coords) AS lon, "
            f"gps_ts, '{athena_name}' AS violation_type, "
            f"'{pq}' AS source_table, year_month "
            f"FROM {pq}"
        )
    sql = "CREATE OR REPLACE VIEW all_violations_pq AS\n" + "\nUNION ALL\n".join(unions)
    logger.info("Creating unified Parquet violations view all_violations_pq ...")
    return run_test_query(athena, sql, "all_violations_pq view")


def create_fleet_monthly_kpi_table(athena):
    """Pre-aggregate fleet driving totals per calendar month.

    Distance: SUM(distance)/1000 (meters per row). Duration: COUNT(*) — one
    second per telemetry row. SUM(time_diff) is not used: values >1s inflate
    totals across gaps. Per-trip total_time/total_distance are unreliable when
    drive_uuid is reused across sessions.
    """
    run_test_query(athena, "DROP TABLE IF EXISTS fleet_monthly_kpi", "drop fleet_monthly_kpi")
    sql = """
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
"""
    return run_test_query(athena, sql.strip(), "fleet_monthly_kpi CTAS")


def create_fleet_weekday_kpi_table(athena):
    """Violations per fleet-month and Israel weekday (for fast weekday charts)."""
    run_test_query(athena, "DROP TABLE IF EXISTS fleet_weekday_kpi", "drop fleet_weekday_kpi")
    sql = """
CREATE TABLE fleet_weekday_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(from_unixtime(ts), '%Y-%m') AS year_month,
  day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date)) AS dow_il,
  CAST(COUNT(*) AS BIGINT) AS violations
FROM all_violations
GROUP BY 1, 2
"""
    return run_test_query(athena, sql.strip(), "fleet_weekday_kpi CTAS")


def create_fleet_hour_kpi_table(athena):
    """Violations per fleet-month and Israel local hour."""
    run_test_query(athena, "DROP TABLE IF EXISTS fleet_hour_kpi", "drop fleet_hour_kpi")
    sql = """
CREATE TABLE fleet_hour_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(from_unixtime(ts), '%Y-%m') AS year_month,
  CAST(hour(at_timezone(from_unixtime(ts), 'Asia/Jerusalem')) AS BIGINT) AS hour_il,
  CAST(COUNT(*) AS BIGINT) AS violations
FROM all_violations
GROUP BY 1, 2
"""
    return run_test_query(athena, sql.strip(), "fleet_hour_kpi CTAS")


def create_fleet_daily_kpi_table(athena):
    """Per-calendar-day (Israel) violation counts for spike detection."""
    run_test_query(athena, "DROP TABLE IF EXISTS fleet_daily_kpi", "drop fleet_daily_kpi")
    sql = """
CREATE TABLE fleet_daily_kpi
WITH (format='PARQUET', write_compression='SNAPPY')
AS
SELECT
  date_format(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date), '%Y-%m-%d') AS d,
  violation_type,
  CAST(COUNT(*) AS BIGINT) AS cnt
FROM all_violations
GROUP BY 1, 2
"""
    return run_test_query(athena, sql.strip(), "fleet_daily_kpi CTAS")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Setup Athena tables")
    parser.add_argument("--parquet", action="store_true", help="Also create Parquet tables and repair partitions")
    parser.add_argument(
        "--fleet-kpi",
        action="store_true",
        help="Create fleet KPI CTAS tables (monthly driving, daily/weekday/hour violations)",
    )
    parser.add_argument(
        "--unified-pq-view",
        action="store_true",
        help="With --parquet, also create all_violations_pq view over *_pq tables",
    )
    args = parser.parse_args()

    glue = boto3.client("glue", region_name=APP_REGION)
    athena = boto3.client("athena", region_name=APP_REGION)

    logger.info("=== Setting up Glue Database ===")
    create_glue_database(glue)

    logger.info("=== Creating Violation Tables (JSON) ===")
    for ddb_table, athena_name in VIOLATION_TABLES.items():
        create_violation_table(glue, ddb_table, athena_name)

    logger.info("=== Creating Drive Agg Table (JSON) ===")
    create_drive_agg_table(glue)

    logger.info("=== Creating Athena Workgroup ===")
    create_athena_workgroup(athena)

    logger.info("=== Creating Unified Violations View ===")
    create_unified_violations_view(athena)

    if args.parquet:
        logger.info("=== Creating Parquet Violation Tables ===")
        for ddb_table, athena_name in VIOLATION_TABLES.items():
            create_parquet_violation_table(glue, ddb_table, athena_name)

        logger.info("=== Creating Parquet Drive Agg Table ===")
        create_parquet_drive_agg_table(glue)

        logger.info("=== Repairing Parquet Partitions ===")
        repair_parquet_partitions(athena)

        if args.unified_pq_view:
            logger.info("=== Creating all_violations_pq view ===")
            create_unified_violations_view_pq(athena)

    if args.fleet_kpi:
        logger.info("=== Fleet KPI CTAS (may take several minutes) ===")
        create_fleet_monthly_kpi_table(athena)
        create_fleet_weekday_kpi_table(athena)
        create_fleet_hour_kpi_table(athena)
        create_fleet_daily_kpi_table(athena)

    logger.info("=== Running Validation Queries ===")
    run_test_query(athena, "SELECT COUNT(*) AS total FROM stop_sign_violations", "stop_sign count")
    run_test_query(athena, "SELECT COUNT(*) AS total FROM all_violations", "all violations count")
    run_test_query(
        athena,
        "SELECT driver, COUNT(*) AS violations FROM all_violations GROUP BY driver ORDER BY violations DESC LIMIT 5",
        "top 5 drivers by violations",
    )

    logger.info("=== SETUP COMPLETE ===")
    logger.info("Database: %s", GLUE_DB)
    logger.info("Workgroup: %s", ATHENA_WORKGROUP)
    logger.info("Bucket: s3://%s/", BUCKET)


if __name__ == "__main__":
    main()
