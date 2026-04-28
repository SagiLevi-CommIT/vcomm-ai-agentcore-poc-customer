"""Athena query layer for VCOMM fleet analytics.

Provides a simple synchronous interface to execute SQL against the
``vcomm_analytics`` Glue database (backed by S3 exports of DynamoDB
tables). Used by fleet-level MCP tools that need aggregation across
all drivers or all tables.

Per-driver operational queries still go through ``vcomm.db.dynamodb``.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

import boto3

logger = logging.getLogger("vcomm.athena")

ATHENA_DATABASE = os.environ.get("ATHENA_DATABASE", "vcomm_analytics")
ATHENA_WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "vcomm-analytics")
ATHENA_REGION = os.environ.get("ATHENA_REGION", "us-east-1")

_MAX_POLL_SECONDS = 120
_POLL_INTERVAL = 0.5

_client_cache: dict[str, Any] = {}


@dataclass
class QueryResult:
    """Wraps Athena query result rows with execution metadata."""

    rows: list[dict[str, str]] = field(default_factory=list)
    data_scanned_bytes: int = 0
    elapsed_seconds: float = 0.0
    query_id: str = ""


def _get_client():
    cached = _client_cache.get("athena")
    if cached:
        return cached
    client = boto3.client("athena", region_name=ATHENA_REGION)
    _client_cache["athena"] = client
    return client


def run_query(
    sql: str,
    database: str | None = None,
    timeout: int = _MAX_POLL_SECONDS,
) -> list[dict[str, str]]:
    """Execute an Athena SQL query and return rows as list of dicts.

    Each dict maps column name -> string value.  Athena returns all
    values as strings; callers cast as needed.

    Raises ``RuntimeError`` if the query fails or times out.
    """
    result = run_query_with_meta(sql, database=database, timeout=timeout)
    return result.rows


def run_query_with_meta(
    sql: str,
    database: str | None = None,
    timeout: int = _MAX_POLL_SECONDS,
) -> QueryResult:
    """Execute an Athena SQL query and return rows plus execution metadata.

    Returns a ``QueryResult`` containing the rows, data scanned in bytes,
    elapsed time, and query execution ID.
    """
    client = _get_client()
    db = database or ATHENA_DATABASE

    logger.info("Athena SQL [%s]: %s", db, sql)
    t0 = time.time()

    resp = client.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": db},
        WorkGroup=ATHENA_WORKGROUP,
    )
    query_id = resp["QueryExecutionId"]

    deadline = t0 + timeout
    while time.time() < deadline:
        status = client.get_query_execution(QueryExecutionId=query_id)
        state = status["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            reason = status["QueryExecution"]["Status"].get(
                "StateChangeReason", "unknown"
            )
            raise RuntimeError(f"Athena query {state}: {reason}")
        time.sleep(_POLL_INTERVAL)
    else:
        raise RuntimeError(
            f"Athena query timed out after {timeout}s (id={query_id})"
        )

    elapsed = time.time() - t0
    stats = status["QueryExecution"].get("Statistics", {})
    data_scanned = stats.get("DataScannedInBytes", 0)

    logger.info(
        "Athena query completed in %.1fs, scanned %s bytes (id=%s)",
        elapsed, f"{data_scanned:,}", query_id,
    )

    rows: list[dict[str, str]] = []
    next_token: str | None = None
    header: list[str] | None = None
    while True:
        kwargs: dict[str, Any] = {"QueryExecutionId": query_id, "MaxResults": 1000}
        if next_token:
            kwargs["NextToken"] = next_token
        result = client.get_query_results(**kwargs)

        result_rows = result["ResultSet"]["Rows"]
        if header is None and result_rows:
            header = [
                col.get("VarCharValue", f"col_{i}")
                for i, col in enumerate(result_rows[0]["Data"])
            ]
            data_rows = result_rows[1:]
        else:
            data_rows = result_rows

        for row in data_rows:
            values = [col.get("VarCharValue", "") for col in row["Data"]]
            rows.append(dict(zip(header, values)))  # type: ignore[arg-type]

        next_token = result.get("NextToken")
        if not next_token:
            break

    logger.info(
        "Athena query %s returned %d rows in %.1fs (scanned %s bytes)",
        query_id, len(rows), time.time() - t0, f"{data_scanned:,}",
    )
    return QueryResult(
        rows=rows,
        data_scanned_bytes=data_scanned,
        elapsed_seconds=round(elapsed, 2),
        query_id=query_id,
    )


def run_query_scalar(sql: str, column: str = "result") -> str | None:
    """Run a query expected to return a single value."""
    rows = run_query(sql)
    if rows:
        return rows[0].get(column, rows[0].get(list(rows[0].keys())[0]))
    return None
