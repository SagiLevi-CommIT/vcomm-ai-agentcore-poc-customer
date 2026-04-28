"""
DynamoDB cross-account query tool for Vcomm fleet safety data.

Assumes a cross-account role in account 610019588209 (us-east-1) to read
FC_* DynamoDB tables containing vehicle safety event aggregations.
"""

import os
import json
import time
import logging
from typing import Any, Dict, List, Optional
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key, Attr
from strands import tool

logger = logging.getLogger("DynamoDBQueryTool")

# Cross-account configuration
CROSS_ACCOUNT_ROLE_ARN = os.environ.get(
    "DYNAMODB_CROSS_ACCOUNT_ROLE_ARN",
    "arn:aws:iam::610019588209:role/role-vcomm-dynamodb-cross-account-read"
)
DYNAMODB_REGION = os.environ.get("DYNAMODB_REGION", "us-east-1")
ROLE_SESSION_NAME = "vcomm-agentcore-dynamodb"

# Available tables
AVAILABLE_TABLES = [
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

# Cache for assumed-role DynamoDB resource
_dynamodb_resource_cache: Dict[str, Any] = {}


class DecimalEncoder(json.JSONEncoder):
    """Handle Decimal types from DynamoDB."""
    def default(self, obj):
        if isinstance(obj, Decimal):
            if obj % 1 == 0:
                return int(obj)
            return float(obj)
        return super().default(obj)


def _get_dynamodb_resource():
    """Get a DynamoDB resource using cross-account role assumption."""
    cache_key = "dynamodb"
    cached = _dynamodb_resource_cache.get(cache_key)

    # Reuse cached resource if credentials haven't expired (refresh every 50 min)
    if cached and (time.time() - cached["timestamp"]) < 3000:
        return cached["resource"]

    logger.info(f"🔑 Assuming cross-account role: {CROSS_ACCOUNT_ROLE_ARN}")
    sts_client = boto3.client("sts")
    assumed = sts_client.assume_role(
        RoleArn=CROSS_ACCOUNT_ROLE_ARN,
        RoleSessionName=ROLE_SESSION_NAME,
        DurationSeconds=3600,
    )
    creds = assumed["Credentials"]

    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=DYNAMODB_REGION,
    )
    resource = session.resource("dynamodb")
    _dynamodb_resource_cache[cache_key] = {
        "resource": resource,
        "timestamp": time.time(),
    }
    logger.info("✅ Cross-account DynamoDB resource obtained successfully")
    return resource


def _convert_item(item: dict) -> dict:
    """Convert DynamoDB Decimal types to Python native types."""
    return json.loads(json.dumps(item, cls=DecimalEncoder))


def _format_table_string(items: List[dict], max_col_width: int = 40) -> str:
    """Format items as a readable ASCII table."""
    if not items:
        return "No data returned."

    all_keys = set()
    for item in items:
        all_keys.update(item.keys())
    keys = sorted(all_keys)

    col_widths = {}
    for key in keys:
        col_widths[key] = min(len(key), max_col_width)
        for item in items:
            val_len = len(str(item.get(key, "")))
            col_widths[key] = min(max(col_widths[key], val_len), max_col_width)

    header = "| " + " | ".join(k.ljust(col_widths[k])[:col_widths[k]] for k in keys) + " |"
    separator = "|" + "|".join("-" * (col_widths[k] + 2) for k in keys) + "|"

    rows = [header, separator]
    for item in items:
        row_vals = [str(item.get(k, "")).ljust(col_widths[k])[:col_widths[k]] for k in keys]
        rows.append("| " + " | ".join(row_vals) + " |")

    return "\n".join(rows)


def _compute_stats(items: List[dict]) -> dict:
    """Compute basic statistics on numeric fields."""
    if not items:
        return {}

    stats = {}
    all_keys = set()
    for item in items:
        all_keys.update(item.keys())

    for key in all_keys:
        values = [item[key] for item in items if key in item]
        numeric_values = []
        for v in values:
            if isinstance(v, (int, float)):
                numeric_values.append(float(v))

        if numeric_values:
            stats[key] = {
                "count": len(numeric_values),
                "min": min(numeric_values),
                "max": max(numeric_values),
                "avg": sum(numeric_values) / len(numeric_values),
            }
        else:
            unique = set(str(v) for v in values)
            if len(unique) <= 20:
                stats[key] = {"unique_values": len(unique), "sample_values": list(unique)[:5]}

    return stats


@tool
def query_dynamodb_table(
    table_name: str,
    operation: str = "scan",
    filter_field: str = "",
    filter_value: str = "",
    filter_operator: str = "eq",
    key_field: str = "",
    key_value: str = "",
    sort_key_field: str = "",
    sort_key_value_start: str = "",
    sort_key_value_end: str = "",
    index_name: str = "",
    limit: int = 100,
    projection_fields: str = "",
) -> str:
    """
    Query or scan a Vcomm fleet safety DynamoDB table (cross-account in us-east-1).

    Available tables (all prefixed FC_ for Fleet Control):
    - FC_Vehicle_red_light_agg: Red light violation events
    - FC_Vehicle_drive_agg: Driving behavior data (speed, distance, acceleration)
    - FC_Vehicle_dangerous_app_agg: Dangerous approach events
    - FC_Vehicle_over_speeding_agg: Over-speeding events with speed readings
    - FC_Vehicle_stop_sign_agg: Stop sign violation events
    - FC_Harsh_turn_maneuvers_agg: Harsh turning events (left/right turns)
    - FC_Line_passing_agg: Line passing/crossing events
    - FC_Vehicle_Curve_speeding_agg: Curve speeding events
    - FC_Vehicle_No_entry_Signs_violation_detection_agg: No-entry sign violations
    - FC_Vehicle_No_Left_Turn_violation_detection_agg: No left turn violations
    - FC_Vehicle_No_Right_Turn_violation_detection_agg: No right turn violations
    - FC_Vehicle_No_Left_UTurn_violation_detection_agg: No left U-turn violations
    - FC_Vehicle_No_Right_UTurn_violation_detection_agg: No right U-turn violations
    - FC_Harsh_braking_agg: Harsh braking events

    All tables share similar schema:
    - Partition key: driver (String) - the driver ID
    - Sort key: ts (Number) - Unix timestamp
    - GSI: Vehicle_ID-ts-index (Vehicle_ID + ts) on most tables
    - Common fields: Vehicle_ID, gps_ts, lat, long, geometry, avg_driver_score, score, speed

    Args:
        table_name: Name of the DynamoDB table (must be one of the FC_* tables listed above)
        operation: "scan" to scan full table, "query" to query by key
        filter_field: Field name to filter on (for scan filter or query filter)
        filter_value: Value to filter by
        filter_operator: Filter operator - "eq", "begins_with", "contains", "gt", "lt", "gte", "lte", "between"
        key_field: Partition key field for query operation (usually "driver" or "Vehicle_ID" if using GSI)
        key_value: Partition key value for query
        sort_key_field: Sort key field for range queries (usually "ts")
        sort_key_value_start: Start value for sort key range (inclusive)
        sort_key_value_end: End value for sort key range (inclusive)
        index_name: GSI index name (e.g., "Vehicle_ID-ts-index" to query by Vehicle_ID)
        limit: Maximum items to return (default 100, max 500)
        projection_fields: Comma-separated list of fields to return (empty = all fields)

    Returns:
        Formatted string with query results, item count, and basic statistics.
    """
    start_time = time.time()

    # Validate table name
    if table_name not in AVAILABLE_TABLES:
        return f"❌ Invalid table name '{table_name}'. Available tables: {', '.join(AVAILABLE_TABLES)}"

    limit = min(limit, 500)

    try:
        dynamodb = _get_dynamodb_resource()
        table = dynamodb.Table(table_name)

        # Build kwargs
        kwargs: Dict[str, Any] = {"Limit": limit}

        # Add projection
        if projection_fields:
            fields = [f.strip() for f in projection_fields.split(",")]
            # Handle reserved words with expression attribute names
            expr_names = {}
            proj_parts = []
            for i, field in enumerate(fields):
                alias = f"#f{i}"
                expr_names[alias] = field
                proj_parts.append(alias)
            kwargs["ProjectionExpression"] = ", ".join(proj_parts)
            kwargs["ExpressionAttributeNames"] = expr_names

        if index_name:
            kwargs["IndexName"] = index_name

        if operation == "query":
            if not key_field or not key_value:
                return "❌ 'query' operation requires key_field and key_value parameters."

            # Build key condition
            key_alias = "#pk"
            val_alias = ":pkval"
            expr_names = kwargs.get("ExpressionAttributeNames", {})
            expr_names[key_alias] = key_field
            kwargs["ExpressionAttributeNames"] = expr_names
            kwargs["ExpressionAttributeValues"] = {val_alias: key_value}
            key_condition = f"{key_alias} = {val_alias}"

            # Add sort key range if specified
            if sort_key_field and sort_key_value_start:
                sk_alias = "#sk"
                expr_names[sk_alias] = sort_key_field
                # Try to convert to number for ts field
                try:
                    sk_start = int(sort_key_value_start)
                    kwargs["ExpressionAttributeValues"][":skstart"] = sk_start
                except ValueError:
                    kwargs["ExpressionAttributeValues"][":skstart"] = sort_key_value_start

                if sort_key_value_end:
                    try:
                        sk_end = int(sort_key_value_end)
                        kwargs["ExpressionAttributeValues"][":skend"] = sk_end
                    except ValueError:
                        kwargs["ExpressionAttributeValues"][":skend"] = sort_key_value_end
                    key_condition += f" AND {sk_alias} BETWEEN :skstart AND :skend"
                else:
                    key_condition += f" AND {sk_alias} >= :skstart"

            kwargs["KeyConditionExpression"] = key_condition

        # Add filter expression (works for both scan and query)
        if filter_field and filter_value:
            ff_alias = "#ff"
            fv_alias = ":ffval"
            expr_names = kwargs.get("ExpressionAttributeNames", {})
            expr_names[ff_alias] = filter_field
            kwargs["ExpressionAttributeNames"] = expr_names

            expr_values = kwargs.get("ExpressionAttributeValues", {})
            # Try numeric conversion
            try:
                expr_values[fv_alias] = int(filter_value)
            except ValueError:
                try:
                    expr_values[fv_alias] = Decimal(filter_value)
                except Exception:
                    expr_values[fv_alias] = filter_value
            kwargs["ExpressionAttributeValues"] = expr_values

            filter_ops = {
                "eq": f"{ff_alias} = {fv_alias}",
                "gt": f"{ff_alias} > {fv_alias}",
                "lt": f"{ff_alias} < {fv_alias}",
                "gte": f"{ff_alias} >= {fv_alias}",
                "lte": f"{ff_alias} <= {fv_alias}",
                "begins_with": f"begins_with({ff_alias}, {fv_alias})",
                "contains": f"contains({ff_alias}, {fv_alias})",
            }
            filter_expr = filter_ops.get(filter_operator, f"{ff_alias} = {fv_alias}")
            kwargs["FilterExpression"] = filter_expr

        # Execute
        logger.info(f"🔍 DynamoDB {operation} on {table_name} | kwargs keys: {list(kwargs.keys())}")

        if operation == "query":
            response = table.query(**kwargs)
        else:
            response = table.scan(**kwargs)

        items = [_convert_item(item) for item in response.get("Items", [])]
        scanned_count = response.get("ScannedCount", 0)
        returned_count = response.get("Count", len(items))

        duration_ms = round((time.time() - start_time) * 1000, 2)

        # Build result
        table_str = _format_table_string(items)
        stats = _compute_stats(items)

        result_parts = [
            f"📊 **DynamoDB {operation.upper()} Results** - `{table_name}`",
            f"Returned: {returned_count} items (scanned: {scanned_count}) in {duration_ms}ms",
            "",
            table_str,
        ]

        if stats:
            result_parts.append("")
            result_parts.append("**Column Statistics:**")
            for col, col_stats in stats.items():
                if "avg" in col_stats:
                    result_parts.append(
                        f"  - {col}: min={col_stats['min']}, max={col_stats['max']}, "
                        f"avg={col_stats['avg']:.2f}, count={col_stats['count']}"
                    )
                elif "unique_values" in col_stats:
                    result_parts.append(
                        f"  - {col}: {col_stats['unique_values']} unique values, "
                        f"samples: {col_stats.get('sample_values', [])}"
                    )

        logger.info(f"✅ DynamoDB {operation} complete: {returned_count} items in {duration_ms}ms")
        return "\n".join(result_parts)

    except Exception as e:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        logger.error(f"❌ DynamoDB {operation} failed on {table_name} after {duration_ms}ms: {e}")
        return f"❌ Error querying {table_name}: {str(e)}"


@tool
def list_dynamodb_tables() -> str:
    """
    List all available Vcomm fleet safety DynamoDB tables and their descriptions.
    Use this to understand what data is available before querying specific tables.

    Returns:
        A formatted list of all available DynamoDB tables with descriptions.
    """
    table_descriptions = {
        "FC_Vehicle_red_light_agg": "Red light violation events - tracks when vehicles run red lights",
        "FC_Vehicle_drive_agg": "Driving behavior data - speed, distance, acceleration, urban/non-urban classification",
        "FC_Vehicle_dangerous_app_agg": "Dangerous approach events - when vehicles approach too fast/close",
        "FC_Vehicle_over_speeding_agg": "Over-speeding events - speed violations with actual speed readings",
        "FC_Vehicle_stop_sign_agg": "Stop sign violation events",
        "FC_Harsh_turn_maneuvers_agg": "Harsh turning events - both left and right harsh turns",
        "FC_Line_passing_agg": "Line passing/crossing events",
        "FC_Vehicle_Curve_speeding_agg": "Curve speeding events - speeding on curves",
        "FC_Vehicle_No_entry_Signs_violation_detection_agg": "No-entry sign violation detections",
        "FC_Vehicle_No_Left_Turn_violation_detection_agg": "No left turn sign violation detections",
        "FC_Vehicle_No_Right_Turn_violation_detection_agg": "No right turn sign violation detections",
        "FC_Vehicle_No_Left_UTurn_violation_detection_agg": "No left U-turn violation detections",
        "FC_Vehicle_No_Right_UTurn_violation_detection_agg": "No right U-turn violation detections",
        "FC_Harsh_braking_agg": "Harsh braking events - sudden/hard braking incidents",
    }

    lines = [
        "📋 **Available Vcomm Fleet Safety DynamoDB Tables**",
        "",
        "All tables are in account 610019588209, region us-east-1.",
        "Common schema: partition key=driver (String), sort key=ts (Number/Unix timestamp).",
        "Most tables have GSI: Vehicle_ID-ts-index (query by Vehicle_ID + timestamp range).",
        "",
        "Common fields across tables:",
        "  - driver: Driver ID (partition key)",
        "  - ts: Unix timestamp (sort key)",
        "  - Vehicle_ID: Vehicle identifier",
        "  - gps_ts: Human-readable GPS timestamp",
        "  - lat, long: GPS coordinates",
        "  - geometry: Spatial geometry (POINT or LINESTRING WKT)",
        "  - avg_driver_score: Driver's average safety score",
        "",
        "Tables:",
    ]
    for name, desc in table_descriptions.items():
        lines.append(f"  • {name}: {desc}")

    return "\n".join(lines)


@tool
def get_dynamodb_table_item_count(table_name: str) -> str:
    """
    Get the approximate item count for a DynamoDB table.

    Args:
        table_name: The DynamoDB table name (must be one of the FC_* tables)

    Returns:
        The approximate item count for the table.
    """
    if table_name not in AVAILABLE_TABLES:
        return f"❌ Invalid table name '{table_name}'. Available: {', '.join(AVAILABLE_TABLES)}"

    try:
        dynamodb = _get_dynamodb_resource()
        table = dynamodb.Table(table_name)
        table.load()
        return f"📊 Table `{table_name}` has approximately {table.item_count} items."
    except Exception as e:
        return f"❌ Error getting item count for {table_name}: {str(e)}"
