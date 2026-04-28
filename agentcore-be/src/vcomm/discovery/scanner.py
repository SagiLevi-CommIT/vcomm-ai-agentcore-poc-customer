"""One-time DynamoDB discovery scanner for VCOMM fleet safety tables.

Scans all 14 FC_* tables to capture schemas, value distributions,
data volumes, and date ranges. The output feeds into playbook authoring
(Phase 2 of the implementation plan).

This is a standalone script -- not part of the runtime.

Usage:
    python -m vcomm.discovery.scanner [--output discovery_report.json]
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("vcomm.discovery")


def _safe_stats(values: list[float]) -> dict:
    """Compute basic statistics, handling edge cases."""
    if not values:
        return {}
    result: dict[str, Any] = {
        "count": len(values),
        "min": min(values),
        "max": max(values),
        "mean": round(statistics.mean(values), 4),
    }
    if len(values) >= 2:
        result["median"] = round(statistics.median(values), 4)
        result["stdev"] = round(statistics.stdev(values), 4)
    return result


def scan_table(table_name: str, dynamodb_resource, dynamodb_client) -> dict:
    """Deep-scan a single DynamoDB table and return a discovery record."""
    log.info("Scanning: %s", table_name)
    t0 = time.time()

    # 1. DescribeTable for metadata
    desc = dynamodb_client.describe_table(TableName=table_name)["Table"]
    item_count = desc.get("ItemCount", 0)
    table_size_bytes = desc.get("TableSizeBytes", 0)

    key_schema = [
        {"name": k["AttributeName"], "type": k["KeyType"]}
        for k in desc.get("KeySchema", [])
    ]
    attribute_defs = {
        a["AttributeName"]: a["AttributeType"]
        for a in desc.get("AttributeDefinitions", [])
    }
    gsis = []
    for gsi in desc.get("GlobalSecondaryIndexes", []):
        gsis.append({
            "name": gsi["IndexName"],
            "key_schema": [
                {"name": k["AttributeName"], "type": k["KeyType"]}
                for k in gsi.get("KeySchema", [])
            ],
            "item_count": gsi.get("ItemCount", 0),
        })

    # 2. Sample items to discover all attributes + value distributions
    table = dynamodb_resource.Table(table_name)
    sample_response = table.scan(Limit=50)
    sample_items = sample_response.get("Items", [])

    all_attributes: dict[str, dict[str, Any]] = {}
    numeric_collectors: dict[str, list[float]] = {}
    string_collectors: dict[str, set[str]] = {}
    driver_ids: set[str] = set()
    vehicle_ids: set[str] = set()
    timestamps: list[int] = []

    for item in sample_items:
        for key, value in item.items():
            if key not in all_attributes:
                all_attributes[key] = {
                    "python_type": type(value).__name__,
                    "present_in_sample": 0,
                }

            all_attributes[key]["present_in_sample"] += 1

            if isinstance(value, (int, float, Decimal)):
                float_val = float(value)
                numeric_collectors.setdefault(key, []).append(float_val)
            elif isinstance(value, str):
                string_collectors.setdefault(key, set()).add(value)

            if key == "driver" and isinstance(value, str):
                driver_ids.add(value)
            elif key == "Vehicle_ID" and isinstance(value, str):
                vehicle_ids.add(value)
            elif key == "ts" and isinstance(value, (int, float, Decimal)):
                timestamps.append(int(value))

    # Build attribute summary
    attribute_summary: dict[str, dict] = {}
    for attr, info in all_attributes.items():
        summary: dict[str, Any] = {
            "type": info["python_type"],
            "present_count": info["present_in_sample"],
            "present_pct": round(100 * info["present_in_sample"] / len(sample_items), 1)
            if sample_items else 0,
        }

        if attr in numeric_collectors:
            summary["stats"] = _safe_stats(numeric_collectors[attr])

        if attr in string_collectors:
            unique_vals = string_collectors[attr]
            summary["unique_count_in_sample"] = len(unique_vals)
            if len(unique_vals) <= 15:
                summary["sample_values"] = sorted(unique_vals)
            else:
                summary["sample_values"] = sorted(unique_vals)[:10]

        attribute_summary[attr] = summary

    # Timestamp range
    ts_range: dict[str, Any] = {}
    if timestamps:
        ts_min = min(timestamps)
        ts_max = max(timestamps)
        ts_range = {
            "min_ts": ts_min,
            "max_ts": ts_max,
            "min_datetime": datetime.fromtimestamp(ts_min, tz=timezone.utc).isoformat(),
            "max_datetime": datetime.fromtimestamp(ts_max, tz=timezone.utc).isoformat(),
        }

    duration_ms = round((time.time() - t0) * 1000)
    log.info(
        "  %s: %d items, %d bytes, %d attributes, %d drivers, %d vehicles (%dms)",
        table_name, item_count, table_size_bytes,
        len(all_attributes), len(driver_ids), len(vehicle_ids), duration_ms,
    )

    return {
        "table_name": table_name,
        "item_count": item_count,
        "table_size_bytes": table_size_bytes,
        "key_schema": key_schema,
        "attribute_definitions": attribute_defs,
        "global_secondary_indexes": gsis,
        "sample_size": len(sample_items),
        "attributes": attribute_summary,
        "unique_drivers_in_sample": sorted(driver_ids),
        "unique_driver_count_in_sample": len(driver_ids),
        "unique_vehicles_in_sample": sorted(vehicle_ids),
        "unique_vehicle_count_in_sample": len(vehicle_ids),
        "timestamp_range": ts_range,
        "scan_duration_ms": duration_ms,
    }


def run_discovery(output_path: Path | None = None) -> dict:
    """Run the full discovery scan across all FC_* tables."""
    from vcomm.db.dynamodb import (
        AVAILABLE_TABLES,
        get_dynamodb_client,
        get_dynamodb_resource,
    )

    log.info("Starting VCOMM DynamoDB discovery scan (%d tables)", len(AVAILABLE_TABLES))
    t0 = time.time()

    dynamodb_resource = get_dynamodb_resource()
    dynamodb_client = get_dynamodb_client()

    tables: list[dict] = []
    total_items = 0
    total_bytes = 0

    for table_name in AVAILABLE_TABLES:
        try:
            result = scan_table(table_name, dynamodb_resource, dynamodb_client)
            tables.append(result)
            total_items += result["item_count"]
            total_bytes += result["table_size_bytes"]
        except Exception as exc:
            log.error("  FAILED scanning %s: %s", table_name, exc)
            tables.append({
                "table_name": table_name,
                "error": str(exc),
            })

    total_duration_ms = round((time.time() - t0) * 1000)

    # Collect all unique drivers across all tables
    all_drivers: set[str] = set()
    all_vehicles: set[str] = set()
    for t in tables:
        all_drivers.update(t.get("unique_drivers_in_sample", []))
        all_vehicles.update(t.get("unique_vehicles_in_sample", []))

    report = {
        "scan_timestamp": datetime.now(timezone.utc).isoformat(),
        "total_tables": len(tables),
        "total_items_approximate": total_items,
        "total_size_bytes": total_bytes,
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "unique_drivers_across_samples": sorted(all_drivers),
        "unique_driver_count": len(all_drivers),
        "unique_vehicles_across_samples": sorted(all_vehicles),
        "unique_vehicle_count": len(all_vehicles),
        "scan_duration_ms": total_duration_ms,
        "access_strategy_recommendation": _recommend_access_strategy(tables),
        "tables": tables,
    }

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        log.info(
            "Discovery report written to %s (%d bytes)",
            output_path,
            output_path.stat().st_size,
        )

    log.info(
        "Discovery complete: %d tables, ~%d items, %.2f MB, %d drivers, %dms",
        len(tables), total_items, total_bytes / (1024 * 1024),
        len(all_drivers), total_duration_ms,
    )

    return report


def _recommend_access_strategy(tables: list[dict]) -> dict:
    """Assess data volumes and recommend DynamoDB access patterns."""
    max_items = max((t.get("item_count", 0) for t in tables), default=0)
    total_items = sum(t.get("item_count", 0) for t in tables)

    needs_pagination = max_items > 50_000
    needs_batching = total_items > 500_000

    return {
        "max_table_items": max_items,
        "total_items": total_items,
        "needs_pagination": needs_pagination,
        "needs_batching": needs_batching,
        "recommendation": (
            "Tables are small enough for direct query/scan with Limit=500. "
            "No pagination or batching required for PoC."
            if not needs_pagination
            else "Some tables exceed 50K items. Add pagination support to scan_table."
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scan all VCOMM FC_* DynamoDB tables and produce a discovery report.",
    )
    parser.add_argument(
        "--output", "-o",
        type=Path,
        default=Path(__file__).resolve().parent / "discovery_report.json",
        help="Output path for the JSON discovery report",
    )
    args = parser.parse_args()
    run_discovery(args.output)


if __name__ == "__main__":
    main()
