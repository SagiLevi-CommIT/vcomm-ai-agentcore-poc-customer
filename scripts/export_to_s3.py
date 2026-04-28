"""Export DynamoDB tables to S3 as NDJSON for Athena analytics.

The cross-account role lacks ExportTableToPointInTime permissions,
so this script scans tables using the existing read role and writes
the data to S3 as newline-delimited JSON files.

Features:
- **Parallel scan** (--parallel): 20 concurrent DynamoDB segments for
  ~15-20x speedup on large tables.  Use this for drive_agg.
- Resume support: tracks progress in an S3 manifest.
- Verification: --verify-only compares DDB item count to S3 manifest.

Usage:
    python scripts/export_to_s3.py --tables drive_agg --parallel
    python scripts/export_to_s3.py --tables violation
    python scripts/export_to_s3.py --verify-only
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
logger = logging.getLogger("export")

DATA_ACCOUNT_ROLE = "arn:aws:iam::610019588209:role/role-vcomm-dynamodb-cross-account-read"
DATA_REGION = "us-east-1"
APP_REGION = "us-east-1"
DEFAULT_BUCKET = "vcomm-poc-analytics-095128162384"

VIOLATION_TABLES = [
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
]

DRIVE_AGG_TABLE = "FC_Vehicle_drive_agg"
MANIFEST_KEY = "vcomm/drive_agg/FC_Vehicle_drive_agg/_manifest.json"


class DecimalEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Decimal):
            return int(o) if o % 1 == 0 else float(o)
        return super().default(o)


def get_ddb_resource():
    sts = boto3.client("sts")
    creds = sts.assume_role(
        RoleArn=DATA_ACCOUNT_ROLE, RoleSessionName="vcomm-export"
    )["Credentials"]
    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=DATA_REGION,
    )
    return session.resource("dynamodb")


def get_s3_client():
    return boto3.client("s3", region_name=APP_REGION)


def ensure_bucket(bucket_name: str) -> None:
    s3 = get_s3_client()
    try:
        s3.head_bucket(Bucket=bucket_name)
        logger.info("Bucket %s already exists", bucket_name)
    except s3.exceptions.ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("404", "NoSuchBucket"):
            logger.info("Creating bucket %s in %s", bucket_name, APP_REGION)
            s3.create_bucket(
                Bucket=bucket_name,
                CreateBucketConfiguration={"LocationConstraint": APP_REGION},
            )
            logger.info("Bucket created")
        else:
            raise


# ---------------------------------------------------------------------------
# Manifest (resume state)
# ---------------------------------------------------------------------------

def load_manifest(s3, bucket: str) -> dict[str, Any]:
    try:
        resp = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
        return json.loads(resp["Body"].read().decode("utf-8"))
    except s3.exceptions.NoSuchKey:
        return {}
    except Exception:
        return {}


def save_manifest(s3, bucket: str, manifest: dict) -> None:
    body = json.dumps(manifest, indent=2, default=str).encode("utf-8")
    s3.put_object(Bucket=bucket, Key=MANIFEST_KEY, Body=body, ContentType="application/json")
    logger.info("Manifest saved: %d chunks, %d total items", manifest.get("chunks_written", 0), manifest.get("total_items", 0))


# ---------------------------------------------------------------------------
# Violation table export (small tables -- full scan + single upload)
# ---------------------------------------------------------------------------

def scan_full_table(ddb, table_name: str) -> list[dict]:
    table = ddb.Table(table_name)
    items: list[dict] = []
    kwargs: dict[str, Any] = {"Limit": 5000}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if last_key is None:
            break
        kwargs["ExclusiveStartKey"] = last_key
        if len(items) % 10000 == 0:
            logger.info("  ... scanned %d items so far", len(items))
    return items


def upload_ndjson(items: list[dict], bucket: str, key: str) -> int:
    if not items:
        logger.info("  No items to upload for %s", key)
        return 0
    lines = [json.dumps(item, cls=DecimalEncoder, ensure_ascii=False) for item in items]
    body = "\n".join(lines)
    s3 = get_s3_client()
    s3.put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="application/json")
    size_mb = round(len(body) / 1024 / 1024, 2)
    logger.info("  Uploaded %d items (%.2f MB) to s3://%s/%s", len(items), size_mb, bucket, key)
    return len(items)


def export_violation_tables(ddb, bucket: str) -> dict[str, int]:
    logger.info("=== Exporting violation tables ===")
    results: dict[str, int] = {}
    total = 0
    for table_name in VIOLATION_TABLES:
        logger.info("Scanning %s ...", table_name)
        items = scan_full_table(ddb, table_name)
        logger.info("  Got %d items", len(items))
        key = f"vcomm/violations/{table_name}/data.json"
        count = upload_ndjson(items, bucket, key)
        results[table_name] = count
        total += count
    logger.info("=== Violation export complete: %d total items ===", total)
    return results


# ---------------------------------------------------------------------------
# drive_agg export (large table -- chunked with resume)
# ---------------------------------------------------------------------------

def export_drive_agg_chunked(
    ddb, bucket: str, chunk_size: int = 100_000, resume: bool = False,
) -> dict[str, Any]:
    """Export FC_Vehicle_drive_agg in chunks with resume support."""
    logger.info("=== Exporting %s (chunked, resume=%s) ===", DRIVE_AGG_TABLE, resume)
    table = ddb.Table(DRIVE_AGG_TABLE)
    s3 = get_s3_client()

    manifest = load_manifest(s3, bucket) if resume else {}
    total_items = manifest.get("total_items", 0)
    chunk_num = manifest.get("chunks_written", 0)
    last_key_json = manifest.get("last_evaluated_key")
    status = manifest.get("status", "")

    if status == "COMPLETE" and resume:
        logger.info("Export already complete per manifest (%d items, %d chunks). Use --no-resume to re-export.",
                     total_items, chunk_num)
        return manifest

    if resume and last_key_json:
        logger.info("Resuming from chunk %d (%d items so far)", chunk_num, total_items)
        last_key = json.loads(last_key_json) if isinstance(last_key_json, str) else last_key_json
    else:
        last_key = None
        total_items = 0
        chunk_num = 0

    chunk_items: list[dict] = []
    kwargs: dict[str, Any] = {"Limit": 5000}
    if last_key:
        kwargs["ExclusiveStartKey"] = last_key
    t0 = time.time()

    while True:
        resp = table.scan(**kwargs)
        batch = resp.get("Items", [])
        chunk_items.extend(batch)
        total_items += len(batch)

        scan_done = resp.get("LastEvaluatedKey") is None

        if len(chunk_items) >= chunk_size or scan_done:
            if chunk_items:
                chunk_num += 1
                lines = [json.dumps(item, cls=DecimalEncoder, ensure_ascii=False) for item in chunk_items]
                body = "\n".join(lines)
                key = f"vcomm/drive_agg/{DRIVE_AGG_TABLE}/chunk_{chunk_num:04d}.json"
                s3.put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="application/json")
                elapsed = time.time() - t0
                rate = total_items / elapsed if elapsed > 0 else 0
                logger.info(
                    "  Chunk %d: %d items (total: %d, %.0f items/s, %.1f min elapsed)",
                    chunk_num, len(chunk_items), total_items, rate, elapsed / 60,
                )
                chunk_items = []

            manifest_data = {
                "status": "COMPLETE" if scan_done else "IN_PROGRESS",
                "table": DRIVE_AGG_TABLE,
                "bucket": bucket,
                "total_items": total_items,
                "chunks_written": chunk_num,
                "chunk_size": chunk_size,
                "last_evaluated_key": resp.get("LastEvaluatedKey"),
                "started_at": manifest.get("started_at", datetime.now(timezone.utc).isoformat()),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            save_manifest(s3, bucket, manifest_data)
            manifest = manifest_data

        if scan_done:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    elapsed = time.time() - t0
    logger.info(
        "=== drive_agg export complete: %d items in %d chunks (%.1f min) ===",
        total_items, chunk_num, elapsed / 60,
    )
    return manifest


# ---------------------------------------------------------------------------
# Parallel scan export (fast -- 20 concurrent segments)
# ---------------------------------------------------------------------------

_print_lock = threading.Lock()


_CRED_REFRESH_SECONDS = 2700  # refresh STS creds every 45 min (session is 60 min)


class _RefreshableDDB:
    """DynamoDB resource wrapper that refreshes STS credentials automatically."""

    def __init__(self, segment_id: int):
        self._segment_id = segment_id
        self._resource = None
        self._refreshed_at = 0.0
        self._refresh()

    def _refresh(self):
        sts = boto3.client("sts")
        creds = sts.assume_role(
            RoleArn=DATA_ACCOUNT_ROLE,
            RoleSessionName=f"vcomm-par-{self._segment_id}",
        )["Credentials"]
        session = boto3.Session(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
            region_name=DATA_REGION,
        )
        self._resource = session.resource("dynamodb")
        self._refreshed_at = time.time()

    def table(self):
        if time.time() - self._refreshed_at > _CRED_REFRESH_SECONDS:
            with _print_lock:
                logger.info("  [seg %02d] Refreshing STS credentials", self._segment_id)
            self._refresh()
        return self._resource.Table(DRIVE_AGG_TABLE)


def _scan_segment(
    segment_id: int,
    total_segments: int,
    bucket: str,
    chunk_size: int,
    t0: float,
) -> tuple[int, int]:
    """Scan one segment of the table and upload NDJSON chunks to S3.

    Returns (segment_id, items_exported).
    Uses _RefreshableDDB to auto-renew STS credentials before they expire.
    """
    ddb = _RefreshableDDB(segment_id)
    s3 = boto3.client("s3", region_name=APP_REGION)

    seg_items = 0
    seg_chunks = 0
    buf: list[dict] = []
    kwargs: dict[str, Any] = {
        "Limit": 5000,
        "Segment": segment_id,
        "TotalSegments": total_segments,
    }

    while True:
        table = ddb.table()  # auto-refreshes creds if needed
        resp = table.scan(**kwargs)
        batch = resp.get("Items", [])
        buf.extend(batch)
        seg_items += len(batch)

        scan_done = resp.get("LastEvaluatedKey") is None

        if len(buf) >= chunk_size or scan_done:
            if buf:
                seg_chunks += 1
                lines = [json.dumps(item, cls=DecimalEncoder, ensure_ascii=False) for item in buf]
                body = "\n".join(lines)
                key = f"vcomm/drive_agg/{DRIVE_AGG_TABLE}/seg_{segment_id:02d}_chunk_{seg_chunks:04d}.json"
                s3.put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="application/json")
                buf = []

                with _print_lock:
                    elapsed = time.time() - t0
                    logger.info(
                        "  [seg %02d] chunk %d done (%d items, %.1f min)",
                        segment_id, seg_chunks, seg_items, elapsed / 60,
                    )

        if scan_done:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    with _print_lock:
        logger.info(
            "  [seg %02d] COMPLETE: %d items in %d chunks",
            segment_id, seg_items, seg_chunks,
        )
    return segment_id, seg_items


def export_drive_agg_parallel(
    bucket: str,
    total_segments: int = 20,
    chunk_size: int = 100_000,
) -> dict[str, Any]:
    """Export FC_Vehicle_drive_agg using parallel DynamoDB Scan segments."""
    logger.info(
        "=== Parallel export of %s (%d segments) ===",
        DRIVE_AGG_TABLE, total_segments,
    )
    s3 = get_s3_client()
    t0 = time.time()

    # Clean up old chunks (both old sequential and old parallel)
    logger.info("Cleaning old drive_agg chunks from S3...")
    prefix = f"vcomm/drive_agg/{DRIVE_AGG_TABLE}/"
    paginator = s3.get_paginator("list_objects_v2")
    keys_to_delete: list[str] = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            k = obj["Key"]
            if k.endswith(".json") and not k.endswith("_manifest.json"):
                keys_to_delete.append(k)

    if keys_to_delete:
        for i in range(0, len(keys_to_delete), 1000):
            batch = keys_to_delete[i:i + 1000]
            s3.delete_objects(
                Bucket=bucket,
                Delete={"Objects": [{"Key": k} for k in batch]},
            )
        logger.info("  Deleted %d old chunk files", len(keys_to_delete))

    # Run parallel scan
    segment_counts: dict[int, int] = {}
    with ThreadPoolExecutor(max_workers=total_segments) as pool:
        futures = {
            pool.submit(_scan_segment, seg, total_segments, bucket, chunk_size, t0): seg
            for seg in range(total_segments)
        }
        for future in as_completed(futures):
            seg_id, count = future.result()
            segment_counts[seg_id] = count

    total_items = sum(segment_counts.values())
    elapsed = time.time() - t0
    rate = total_items / elapsed if elapsed > 0 else 0

    logger.info(
        "=== Parallel export COMPLETE: %d items in %.1f min (%.0f items/s) ===",
        total_items, elapsed / 60, rate,
    )

    # Save manifest
    manifest = {
        "status": "COMPLETE",
        "table": DRIVE_AGG_TABLE,
        "bucket": bucket,
        "total_items": total_items,
        "segments": total_segments,
        "segment_counts": {str(k): v for k, v in sorted(segment_counts.items())},
        "elapsed_seconds": round(elapsed, 1),
        "items_per_second": round(rate, 0),
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "method": "parallel_scan",
    }
    save_manifest(s3, bucket, manifest)

    return manifest


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def verify_export(ddb, bucket: str) -> None:
    """Compare DDB item counts against S3 export counts."""
    logger.info("=== Verification ===")
    s3 = get_s3_client()

    logger.info("--- Violation tables ---")
    for table_name in VIOLATION_TABLES:
        table = ddb.Table(table_name)
        table.load()
        ddb_count = table.item_count
        s3_key = f"vcomm/violations/{table_name}/data.json"
        try:
            resp = s3.get_object(Bucket=bucket, Key=s3_key)
            body = resp["Body"].read().decode("utf-8")
            s3_count = len([line for line in body.strip().split("\n") if line.strip()]) if body.strip() else 0
        except Exception:
            s3_count = 0
        match = "OK" if ddb_count == s3_count else f"MISMATCH (delta={s3_count - ddb_count})"
        logger.info("  %s: DDB=%d S3=%d %s", table_name, ddb_count, s3_count, match)

    logger.info("--- drive_agg ---")
    table = ddb.Table(DRIVE_AGG_TABLE)
    table.load()
    ddb_count = table.item_count

    manifest = load_manifest(s3, bucket)
    s3_count = manifest.get("total_items", 0)
    status = manifest.get("status", "UNKNOWN")
    chunks = manifest.get("chunks_written", 0)

    if status == "COMPLETE":
        tolerance = abs(ddb_count - s3_count) / max(ddb_count, 1)
        if tolerance <= 0.001:
            verdict = "OK (within 0.1% tolerance)"
        else:
            verdict = f"MISMATCH (delta={s3_count - ddb_count}, {tolerance:.2%})"
    else:
        verdict = f"INCOMPLETE (status={status})"

    logger.info(
        "  %s: DDB=%d S3=%d chunks=%d status=%s %s",
        DRIVE_AGG_TABLE, ddb_count, s3_count, chunks, status, verdict,
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Export DynamoDB tables to S3")
    parser.add_argument("--tables", choices=["violation", "drive_agg", "all"], default="all")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--resume", action="store_true", help="Resume interrupted drive_agg export")
    parser.add_argument("--verify-only", action="store_true", help="Only verify counts, no export")
    parser.add_argument("--chunk-size", type=int, default=100_000, help="Items per drive_agg chunk")
    parser.add_argument("--parallel", action="store_true", help="Use parallel scan (20 segments) for drive_agg")
    parser.add_argument("--segments", type=int, default=20, help="Number of parallel scan segments (default 20)")
    args = parser.parse_args()

    logger.info("Bucket: %s", args.bucket)
    ensure_bucket(args.bucket)

    if args.verify_only:
        ddb = get_ddb_resource()
        verify_export(ddb, args.bucket)
        return

    if args.tables in ("violation", "all"):
        ddb = get_ddb_resource()
        export_violation_tables(ddb, args.bucket)

    if args.tables in ("drive_agg", "all"):
        if args.parallel:
            export_drive_agg_parallel(
                args.bucket,
                total_segments=args.segments,
                chunk_size=args.chunk_size,
            )
        else:
            ddb = get_ddb_resource()
            export_drive_agg_chunked(ddb, args.bucket, chunk_size=args.chunk_size, resume=args.resume)

    ddb = get_ddb_resource()
    verify_export(ddb, args.bucket)
    logger.info("ALL EXPORTS COMPLETE")


if __name__ == "__main__":
    main()
