"""Convert NDJSON exports in S3 to Parquet with year_month partitioning.

Reads existing NDJSON files, converts to Parquet with Snappy compression,
and writes to a parallel S3 prefix partitioned by year_month for efficient
Athena queries.

After conversion, run setup_athena.py --parquet to create the Glue tables.

Usage:
    pip install pyarrow   # if not installed
    .venv\\Scripts\\python scripts\\convert_to_parquet.py
    .venv\\Scripts\\python scripts\\convert_to_parquet.py --tables violation
    .venv\\Scripts\\python scripts\\convert_to_parquet.py --tables drive_agg
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import boto3

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:
    raise SystemExit(
        "pyarrow is required: pip install pyarrow\n"
        "Add it to scripts/requirements.txt, NOT agentcore-be/requirements.txt"
    )

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
logger = logging.getLogger("parquet")

APP_REGION = "us-east-1"
DEFAULT_BUCKET = "vcomm-poc-analytics-095128162384"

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

VIOLATION_SCHEMA = pa.schema([
    ("ts", pa.int64()),
    ("driver", pa.string()),
    ("vehicle_id", pa.string()),
    ("drive_uuid", pa.int64()),
    ("avg_driver_score", pa.float64()),
    ("lat", pa.float64()),
    ("long", pa.float64()),
    ("y_coords", pa.float64()),
    ("x_coords", pa.float64()),
    ("gps_ts", pa.string()),
    ("address", pa.string()),
    ("total", pa.int64()),
    ("distance", pa.float64()),
    ("speed_x", pa.float64()),
    ("geometry", pa.string()),
])

DRIVE_AGG_SCHEMA = pa.schema([
    ("ts", pa.int64()),
    ("driver", pa.string()),
    ("vehicle_id", pa.string()),
    ("drive_uuid", pa.int64()),
    ("avg_driver_score", pa.float64()),
    ("lat", pa.float64()),
    ("long", pa.float64()),
    ("y_coords", pa.float64()),
    ("x_coords", pa.float64()),
    ("gps_ts", pa.string()),
    ("address", pa.string()),
    ("total", pa.int64()),
    ("distance", pa.float64()),
    ("speed_x", pa.float64()),
])


def _safe_val(val: Any, target_type: pa.DataType) -> Any:
    """Coerce a JSON value to the target Arrow type, returning None on failure."""
    if val is None:
        return None
    try:
        if pa.types.is_int64(target_type):
            return int(float(val)) if val != "" else None
        if pa.types.is_float64(target_type):
            return float(val) if val != "" else None
        return str(val)
    except (ValueError, TypeError):
        return None


def _ts_to_month(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")


def read_ndjson_from_s3(s3, bucket: str, key: str) -> list[dict]:
    """Read a single NDJSON file from S3 and return parsed dicts."""
    resp = s3.get_object(Bucket=bucket, Key=key)
    body = resp["Body"].read().decode("utf-8")
    items = []
    for line in body.strip().split("\n"):
        line = line.strip()
        if line:
            items.append(json.loads(line))
    return items


def items_to_partitioned_tables(
    items: list[dict], schema: pa.Schema,
) -> dict[str, pa.Table]:
    """Group items by year_month and convert each group to an Arrow Table."""
    by_month: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        ts = item.get("ts")
        if ts is None or ts == "":
            continue
        try:
            ts_int = int(float(ts))
        except (ValueError, TypeError):
            continue
        ym = _ts_to_month(ts_int)
        by_month[ym].append(item)

    tables: dict[str, pa.Table] = {}
    for ym, month_items in by_month.items():
        columns: dict[str, list] = {field.name: [] for field in schema}
        for item in month_items:
            for field in schema:
                raw = item.get(field.name, item.get(field.name.replace("vehicle_id", "Vehicle_ID"), None))
                if raw is None and field.name == "vehicle_id":
                    raw = item.get("Vehicle_ID")
                if raw is None and field.name == "drive_uuid":
                    raw = item.get("drive_UUID")
                columns[field.name].append(_safe_val(raw, field.type))
        arrays = [pa.array(columns[f.name], type=f.type) for f in schema]
        tables[ym] = pa.table(arrays, schema=schema)
    return tables


def upload_parquet(s3, table: pa.Table, bucket: str, key: str) -> int:
    buf = io.BytesIO()
    pq.write_table(table, buf, compression="snappy")
    buf.seek(0)
    s3.put_object(Bucket=bucket, Key=key, Body=buf.getvalue(), ContentType="application/octet-stream")
    size_mb = round(buf.tell() / 1024 / 1024, 2)
    logger.info("  Uploaded %d rows (%.2f MB) to s3://%s/%s", table.num_rows, size_mb, bucket, key)
    return table.num_rows


def convert_violation_tables(s3, bucket: str) -> None:
    logger.info("=== Converting violation tables to Parquet ===")
    total = 0
    for ddb_name, ath_name in VIOLATION_TABLES.items():
        src_key = f"vcomm/violations/{ddb_name}/data.json"
        logger.info("Reading %s ...", src_key)
        try:
            items = read_ndjson_from_s3(s3, bucket, src_key)
        except Exception as e:
            logger.warning("  Skipped %s: %s", ddb_name, e)
            continue
        if not items:
            logger.info("  Empty, skipping")
            continue
        logger.info("  %d items read", len(items))

        partitions = items_to_partitioned_tables(items, VIOLATION_SCHEMA)
        for ym, table in sorted(partitions.items()):
            dest_key = f"vcomm/violations_pq/{ath_name}/year_month={ym}/data.parquet"
            total += upload_parquet(s3, table, bucket, dest_key)
    logger.info("=== Violation Parquet conversion complete: %d total rows ===", total)


def convert_drive_agg(s3, bucket: str) -> None:
    logger.info("=== Converting drive_agg to Parquet ===")
    prefix = "vcomm/drive_agg/FC_Vehicle_drive_agg/"

    paginator = s3.get_paginator("list_objects_v2")
    chunk_keys = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(".json") and "chunk_" in key:
                chunk_keys.append(key)
    chunk_keys.sort()
    logger.info("Found %d chunks to convert", len(chunk_keys))

    monthly_buffers: dict[str, list[dict]] = defaultdict(list)
    total_items = 0
    for i, chunk_key in enumerate(chunk_keys, 1):
        logger.info("  Reading chunk %d/%d: %s", i, len(chunk_keys), chunk_key.split("/")[-1])
        items = read_ndjson_from_s3(s3, bucket, chunk_key)
        total_items += len(items)
        for item in items:
            ts = item.get("ts")
            if ts is None or ts == "":
                continue
            try:
                ym = _ts_to_month(int(float(ts)))
            except (ValueError, TypeError):
                continue
            monthly_buffers[ym].append(item)

        if total_items % 500_000 == 0:
            logger.info("    ... processed %d items so far (%d months)", total_items, len(monthly_buffers))

    logger.info("Writing Parquet partitions for %d months (%d total items)...", len(monthly_buffers), total_items)
    total_written = 0
    for ym in sorted(monthly_buffers.keys()):
        items = monthly_buffers[ym]
        partitions = items_to_partitioned_tables(items, DRIVE_AGG_SCHEMA)
        for _, table in partitions.items():
            dest_key = f"vcomm/drive_agg_pq/FC_Vehicle_drive_agg/year_month={ym}/data.parquet"
            total_written += upload_parquet(s3, table, bucket, dest_key)

    logger.info("=== drive_agg Parquet conversion complete: %d rows written ===", total_written)


def main():
    parser = argparse.ArgumentParser(description="Convert NDJSON to Parquet")
    parser.add_argument("--tables", choices=["violation", "drive_agg", "all"], default="all")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    args = parser.parse_args()

    s3 = boto3.client("s3", region_name=APP_REGION)

    if args.tables in ("violation", "all"):
        convert_violation_tables(s3, args.bucket)
    if args.tables in ("drive_agg", "all"):
        convert_drive_agg(s3, args.bucket)

    logger.info("CONVERSION COMPLETE")


if __name__ == "__main__":
    main()
