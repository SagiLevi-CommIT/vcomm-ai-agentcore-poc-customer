"""Incremental DynamoDB-to-S3 export using ts-based high-water-mark.

Simple append-only strategy: scans DDB for items with ts > last known
high-water-mark, writes new items as NDJSON to S3, and updates the
manifest.

ASSUMPTIONS (documented for POC):
- Data is append-like: new events have ts > max(existing ts).
- No backdated inserts or in-place updates for already-exported data.
- If these assumptions break, recovery is a full re-export.
- Production would use DynamoDB Streams or CDC instead.

Usage:
    .venv\\Scripts\\python scripts\\incremental_export.py
    .venv\\Scripts\\python scripts\\incremental_export.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
logger = logging.getLogger("incremental")

DATA_ACCOUNT_ROLE = "arn:aws:iam::610019588209:role/role-vcomm-dynamodb-cross-account-read"
DATA_REGION = "us-east-1"
APP_REGION = "us-east-1"
DEFAULT_BUCKET = "vcomm-poc-analytics-095128162384"

ALL_TABLES = [
    "FC_Vehicle_red_light_agg",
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
    "FC_Vehicle_drive_agg",
]

VIOLATION_TABLES = [t for t in ALL_TABLES if t != "FC_Vehicle_drive_agg"]

MANIFEST_KEY = "vcomm/incremental/_manifest.json"


class DecimalEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Decimal):
            return int(o) if o % 1 == 0 else float(o)
        return super().default(o)


def get_ddb_resource():
    sts = boto3.client("sts")
    creds = sts.assume_role(
        RoleArn=DATA_ACCOUNT_ROLE, RoleSessionName="vcomm-incr-export"
    )["Credentials"]
    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=DATA_REGION,
    )
    return session.resource("dynamodb")


def load_manifest(s3, bucket: str) -> dict:
    try:
        resp = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
        return json.loads(resp["Body"].read().decode("utf-8"))
    except Exception:
        return {}


def save_manifest(s3, bucket: str, manifest: dict) -> None:
    body = json.dumps(manifest, indent=2, default=str).encode("utf-8")
    s3.put_object(Bucket=bucket, Key=MANIFEST_KEY, Body=body, ContentType="application/json")


def scan_new_items(ddb, table_name: str, high_water: int) -> list[dict]:
    """Scan for items with ts > high_water. For violation tables only (small)."""
    table = ddb.Table(table_name)
    items: list[dict] = []
    kwargs: dict[str, Any] = {
        "FilterExpression": "ts > :hw",
        "ExpressionAttributeValues": {":hw": high_water},
        "Limit": 5000,
    }
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if last_key is None:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return items


def upload_ndjson(items: list[dict], s3, bucket: str, key: str) -> int:
    if not items:
        return 0
    lines = [json.dumps(item, cls=DecimalEncoder, ensure_ascii=False) for item in items]
    body = "\n".join(lines)
    s3.put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="application/json")
    logger.info("  Uploaded %d items to s3://%s/%s", len(items), bucket, key)
    return len(items)


def run_incremental(bucket: str, dry_run: bool = False) -> None:
    s3 = boto3.client("s3", region_name=APP_REGION)
    ddb = get_ddb_resource()
    manifest = load_manifest(s3, bucket)
    high_water_marks = manifest.get("high_water_marks", {})
    now_ts = int(time.time())
    now_iso = datetime.now(timezone.utc).isoformat()

    delta_summary: dict[str, dict] = {}

    for table_name in VIOLATION_TABLES:
        hw = high_water_marks.get(table_name, 0)
        logger.info("Table: %s (high_water=%d)", table_name, hw)
        new_items = scan_new_items(ddb, table_name, hw)

        if not new_items:
            logger.info("  No new items")
            delta_summary[table_name] = {"new_items": 0}
            continue

        max_ts = max(int(item.get("ts", 0)) for item in new_items)
        new_drivers = len({str(item.get("driver", "")) for item in new_items})

        delta_summary[table_name] = {
            "new_items": len(new_items),
            "max_ts": max_ts,
            "new_drivers": new_drivers,
        }

        if dry_run:
            logger.info("  [DRY RUN] Would upload %d items (max_ts=%d)", len(new_items), max_ts)
            continue

        s3_key = f"vcomm/violations/{table_name}/incremental_{now_ts}.json"
        upload_ndjson(new_items, s3, bucket, s3_key)
        high_water_marks[table_name] = max_ts

    logger.info("--- drive_agg incremental ---")
    da_hw = high_water_marks.get("FC_Vehicle_drive_agg", 0)
    if da_hw > 0:
        logger.info("drive_agg: scanning for ts > %d ...", da_hw)
        da_items = scan_new_items(ddb, "FC_Vehicle_drive_agg", da_hw)
        if da_items:
            max_ts = max(int(item.get("ts", 0)) for item in da_items)
            delta_summary["FC_Vehicle_drive_agg"] = {
                "new_items": len(da_items),
                "max_ts": max_ts,
            }
            if not dry_run:
                s3_key = f"vcomm/drive_agg/FC_Vehicle_drive_agg/incremental_{now_ts}.json"
                upload_ndjson(da_items, s3, bucket, s3_key)
                high_water_marks["FC_Vehicle_drive_agg"] = max_ts
            else:
                logger.info("  [DRY RUN] Would upload %d items", len(da_items))
        else:
            logger.info("  No new items")
            delta_summary["FC_Vehicle_drive_agg"] = {"new_items": 0}
    else:
        logger.info("drive_agg: no high water mark set (run full export first)")
        delta_summary["FC_Vehicle_drive_agg"] = {"new_items": 0, "note": "no high water mark"}

    if not dry_run:
        manifest = {
            "last_incremental_ts": now_iso,
            "high_water_marks": high_water_marks,
            "last_delta": delta_summary,
            "assumptions": "Append-only data. No backdated inserts. Recovery: full re-export.",
        }
        save_manifest(s3, bucket, manifest)

    total_new = sum(d.get("new_items", 0) for d in delta_summary.values())
    logger.info("")
    logger.info("=== Incremental export %s ===", "DRY RUN" if dry_run else "COMPLETE")
    logger.info("Total new items: %d", total_new)
    for t, d in delta_summary.items():
        if d.get("new_items", 0) > 0:
            logger.info("  %s: +%d items", t, d["new_items"])


def main():
    parser = argparse.ArgumentParser(description="Incremental DynamoDB to S3 export")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--dry-run", action="store_true", help="Scan for new items but don't upload")
    args = parser.parse_args()

    run_incremental(args.bucket, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
