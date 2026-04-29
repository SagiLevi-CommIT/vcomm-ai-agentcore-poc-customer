"""DynamoDB access layer for VCOMM fleet safety data.

Provides low-level query/scan operations against FC_* tables in
account 610019588209 (us-east-1). Uses the task/execution role attached
to the runtime directly — no STS role assumption required since the
runtime and DynamoDB tables are in the same account.

All query and scan functions paginate to completion by default so that
analytical results are based on the FULL dataset.
"""

from __future__ import annotations

import json
import logging
import os
from decimal import Decimal
from typing import Any

import boto3

logger = logging.getLogger("vcomm.db")

DYNAMODB_REGION = os.environ.get("DYNAMODB_REGION", "us-east-1")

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

_PAGE_SIZE = 5000

# Module-level singletons — boto3 clients are thread-safe and reusable
_dynamodb_resource = None
_dynamodb_client = None


class DecimalEncoder(json.JSONEncoder):
    """Handle Decimal types from DynamoDB responses."""

    def default(self, obj):
        if isinstance(obj, Decimal):
            return int(obj) if obj % 1 == 0 else float(obj)
        return super().default(obj)


def get_dynamodb_resource():
    """Get a DynamoDB resource using the attached IAM role (task/instance profile)."""
    global _dynamodb_resource  # noqa: PLW0603
    if _dynamodb_resource is None:
        logger.info("Creating DynamoDB resource (region=%s)", DYNAMODB_REGION)
        _dynamodb_resource = boto3.resource("dynamodb", region_name=DYNAMODB_REGION)
    return _dynamodb_resource


def get_dynamodb_client():
    """Get a low-level DynamoDB client using the attached IAM role."""
    global _dynamodb_client  # noqa: PLW0603
    if _dynamodb_client is None:
        logger.info("Creating DynamoDB client (region=%s)", DYNAMODB_REGION)
        _dynamodb_client = boto3.client("dynamodb", region_name=DYNAMODB_REGION)
    return _dynamodb_client


def convert_item(item: dict) -> dict:
    """Convert DynamoDB Decimal types to Python native types."""
    return json.loads(json.dumps(item, cls=DecimalEncoder))


def describe_table(table_name: str) -> dict:
    """Return DynamoDB DescribeTable output for a table."""
    client = get_dynamodb_client()
    return client.describe_table(TableName=table_name)["Table"]


def query_table(
    table_name: str,
    key_field: str,
    key_value: str,
    sort_key_start: int | None = None,
    sort_key_end: int | None = None,
    index_name: str = "",
    limit: int | None = None,
    scan_forward: bool = True,
    filter_expression: str = "",
    expression_values: dict | None = None,
    projection_fields: list[str] | None = None,
) -> list[dict]:
    """Query a DynamoDB table by partition key with optional sort key range.

    Paginates automatically to retrieve ALL matching items.  Pass an
    explicit ``limit`` only when a preview / sample is intentionally needed
    (e.g. schema discovery).

    Returns converted items (Decimals -> native Python types).
    """
    dynamodb = get_dynamodb_resource()
    table = dynamodb.Table(table_name)

    base_kwargs: dict[str, Any] = {
        "ScanIndexForward": scan_forward,
    }

    if index_name:
        base_kwargs["IndexName"] = index_name

    expr_names: dict[str, str] = {}
    expr_values_map: dict[str, Any] = {}

    pk_alias = "#pk"
    expr_names[pk_alias] = key_field
    expr_values_map[":pkval"] = key_value
    key_condition = f"{pk_alias} = :pkval"

    if sort_key_start is not None:
        sk_alias = "#sk"
        expr_names[sk_alias] = "ts"
        expr_values_map[":skstart"] = sort_key_start
        if sort_key_end is not None:
            expr_values_map[":skend"] = sort_key_end
            key_condition += f" AND {sk_alias} BETWEEN :skstart AND :skend"
        else:
            key_condition += f" AND {sk_alias} >= :skstart"

    base_kwargs["KeyConditionExpression"] = key_condition

    if projection_fields:
        proj_parts = []
        for i, field in enumerate(projection_fields):
            alias = f"#p{i}"
            expr_names[alias] = field
            proj_parts.append(alias)
        base_kwargs["ProjectionExpression"] = ", ".join(proj_parts)

    if filter_expression and expression_values:
        base_kwargs["FilterExpression"] = filter_expression
        expr_values_map.update(expression_values)

    base_kwargs["ExpressionAttributeNames"] = expr_names
    base_kwargs["ExpressionAttributeValues"] = expr_values_map

    all_items: list[dict] = []
    last_key: dict | None = None

    while True:
        kwargs = {**base_kwargs, "Limit": _PAGE_SIZE}
        if last_key:
            kwargs["ExclusiveStartKey"] = last_key

        response = table.query(**kwargs)
        all_items.extend(convert_item(item) for item in response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")

        if limit is not None and len(all_items) >= limit:
            return all_items[:limit]

        if last_key is None:
            break

    return all_items


def scan_table(
    table_name: str,
    limit: int = _PAGE_SIZE,
    filter_expression: str = "",
    expression_attribute_names: dict | None = None,
    expression_attribute_values: dict | None = None,
    projection_fields: list[str] | None = None,
    exclusive_start_key: dict | None = None,
) -> tuple[list[dict], dict | None]:
    """Scan a single page from a DynamoDB table.

    Returns (items, last_evaluated_key). last_evaluated_key is None
    when there are no more pages.
    """
    dynamodb = get_dynamodb_resource()
    table = dynamodb.Table(table_name)

    kwargs: dict[str, Any] = {"Limit": limit}

    expr_names = expression_attribute_names or {}
    expr_values = expression_attribute_values or {}

    if projection_fields:
        proj_parts = []
        for i, field in enumerate(projection_fields):
            alias = f"#p{i}"
            expr_names[alias] = field
            proj_parts.append(alias)
        kwargs["ProjectionExpression"] = ", ".join(proj_parts)

    if filter_expression:
        kwargs["FilterExpression"] = filter_expression

    if expr_names:
        kwargs["ExpressionAttributeNames"] = expr_names
    if expr_values:
        kwargs["ExpressionAttributeValues"] = expr_values
    if exclusive_start_key:
        kwargs["ExclusiveStartKey"] = exclusive_start_key

    response = table.scan(**kwargs)
    items = [convert_item(item) for item in response.get("Items", [])]
    last_key = response.get("LastEvaluatedKey")
    return items, last_key


def scan_all(
    table_name: str,
    max_items: int | None = None,
    projection_fields: list[str] | None = None,
) -> list[dict]:
    """Paginated scan that retrieves ALL items from a table.

    When ``max_items`` is None (the default) the scan runs to completion.
    Use ``max_items`` only as a safety valve for intentionally limited
    previews (e.g. schema discovery).
    """
    all_items: list[dict] = []
    last_key: dict | None = None

    while True:
        page_size = _PAGE_SIZE
        if max_items is not None:
            remaining = max_items - len(all_items)
            if remaining <= 0:
                break
            page_size = min(page_size, remaining)

        items, last_key = scan_table(
            table_name,
            limit=page_size,
            projection_fields=projection_fields,
            exclusive_start_key=last_key,
        )
        all_items.extend(items)

        if last_key is None:
            break

    return all_items


def get_item_count(table_name: str) -> int:
    """Get approximate item count for a table (from table metadata)."""
    dynamodb = get_dynamodb_resource()
    table = dynamodb.Table(table_name)
    table.load()
    return table.item_count
