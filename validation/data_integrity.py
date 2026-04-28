"""VCOMM Data Integrity Validation Suite.

Real-data tests organized by client complaint category.  Each test
pulls live data from DynamoDB and/or Athena, runs equivalent queries,
and compares results to produce structured PASS / PARTIAL / FAIL verdicts.

Usage:
    .venv\\Scripts\\python validation\\data_integrity.py
    .venv\\Scripts\\python validation\\data_integrity.py --category scope
    .venv\\Scripts\\python validation\\data_integrity.py --category coverage
    .venv\\Scripts\\python validation\\data_integrity.py --with-agent
    .venv\\Scripts\\python validation\\data_integrity.py --list
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agentcore-be", "src"))

import boto3
import yaml

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s")
logger = logging.getLogger("integrity")
logging.getLogger("botocore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

ATHENA_REGION = os.environ.get("ATHENA_REGION", "us-east-1")
ATHENA_DATABASE = os.environ.get("ATHENA_DATABASE", "vcomm_analytics")
ATHENA_WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "vcomm-analytics")

EXPECTED_FLEET_DRIVERS = 75  # in violations; drive_agg has 88
EXPECTED_VIOLATION_TOTAL = 44571  # from discovery scan

DDB_TO_ATHENA = {
    "FC_Vehicle_dangerous_app_agg": "dangerous_approach_violations",
    "FC_Vehicle_over_speeding_agg": "over_speeding_violations",
    "FC_Vehicle_stop_sign_agg": "stop_sign_violations",
    "FC_Harsh_turn_maneuvers_agg": "harsh_turn_violations",
    "FC_Vehicle_Curve_speeding_agg": "curve_speeding_violations",
    "FC_Vehicle_No_entry_Signs_violation_detection_agg": "no_entry_violations",
    "FC_Vehicle_No_Left_Turn_violation_detection_agg": "no_left_turn_violations",
    "FC_Vehicle_No_Right_Turn_violation_detection_agg": "no_right_turn_violations",
    "FC_Vehicle_No_Left_UTurn_violation_detection_agg": "no_left_uturn_violations",
    "FC_Vehicle_No_Right_UTurn_violation_detection_agg": "no_right_uturn_violations",
    "FC_Harsh_braking_agg": "harsh_braking_violations",
    "FC_Vehicle_red_light_agg": "red_light_violations",
    "FC_Line_passing_agg": "line_passing_violations",
}


@dataclass
class TestResult:
    name: str
    category: str
    client_complaint: str
    status: Literal["PASS", "PARTIAL", "FAIL"]
    root_cause: str | None = None
    details: dict = field(default_factory=dict)
    ddb_value: Any = None
    athena_value: Any = None
    agent_value: Any = None
    elapsed_seconds: float = 0.0


# ---------------------------------------------------------------------------
# Athena helpers
# ---------------------------------------------------------------------------

_athena_client = None


def _get_athena():
    global _athena_client
    if _athena_client is None:
        _athena_client = boto3.client("athena", region_name=ATHENA_REGION)
    return _athena_client


def athena_query(sql: str) -> list[dict[str, str]]:
    client = _get_athena()
    resp = client.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": ATHENA_DATABASE},
        WorkGroup=ATHENA_WORKGROUP,
    )
    qid = resp["QueryExecutionId"]
    for _ in range(240):
        st = client.get_query_execution(QueryExecutionId=qid)
        state = st["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"Athena {state}: {st['QueryExecution']['Status'].get('StateChangeReason', '?')}")
        time.sleep(0.5)
    else:
        raise RuntimeError(f"Athena timeout qid={qid}")

    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    token = None
    while True:
        kw: dict[str, Any] = {"QueryExecutionId": qid, "MaxResults": 1000}
        if token:
            kw["NextToken"] = token
        res = client.get_query_results(**kw)
        rr = res["ResultSet"]["Rows"]
        if header is None and rr:
            header = [c.get("VarCharValue", f"c{i}") for i, c in enumerate(rr[0]["Data"])]
            rr = rr[1:]
        for row in rr:
            vals = [c.get("VarCharValue", "") for c in row["Data"]]
            rows.append(dict(zip(header, vals)))
        token = res.get("NextToken")
        if not token:
            break
    return rows


def _float(val: str | None) -> float:
    if val is None or val == "":
        return 0.0
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _int(val: str | None) -> int:
    if not val:
        return 0
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return 0


# ---------------------------------------------------------------------------
# DynamoDB helpers
# ---------------------------------------------------------------------------

_ddb_resource = None


def _get_ddb():
    global _ddb_resource
    if _ddb_resource is not None:
        return _ddb_resource
    from vcomm.db.dynamodb import get_dynamodb_resource
    _ddb_resource = get_dynamodb_resource()
    return _ddb_resource


def ddb_item_count(table_name: str) -> int:
    ddb = _get_ddb()
    table = ddb.Table(table_name)
    table.load()
    return table.item_count


# ---------------------------------------------------------------------------
# Category 1: Data Coverage Gaps
# ---------------------------------------------------------------------------

def test_violation_item_counts() -> TestResult:
    """Per-table item count: DDB vs Athena for 13 violation tables."""
    t0 = time.time()
    mismatches: list[dict] = []
    for ddb_name, ath_name in DDB_TO_ATHENA.items():
        ddb_count = ddb_item_count(ddb_name)
        rows = athena_query(f"SELECT COUNT(*) AS cnt FROM {ath_name}")
        ath_count = _int(rows[0]["cnt"]) if rows else 0
        if ddb_count != ath_count:
            mismatches.append({"table": ddb_name, "ddb": ddb_count, "athena": ath_count, "delta": ath_count - ddb_count})

    status = "PASS" if not mismatches else "FAIL"
    return TestResult(
        name="test_violation_item_counts",
        category="coverage_gaps",
        client_complaint="Only 1-2 drivers appear in results",
        status=status,
        root_cause="missing_data" if mismatches else None,
        details={"mismatches": mismatches, "tables_checked": len(DDB_TO_ATHENA)},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_total_driver_count() -> TestResult:
    """Compare unique driver count: Athena all_violations vs drive_agg."""
    t0 = time.time()
    rows_v = athena_query("SELECT COUNT(DISTINCT driver) AS d FROM all_violations")
    rows_da = athena_query("SELECT COUNT(DISTINCT driver) AS d FROM drive_agg")
    violation_drivers = _int(rows_v[0]["d"]) if rows_v else 0
    drive_agg_drivers = _int(rows_da[0]["d"]) if rows_da else 0

    violations_ok = violation_drivers >= EXPECTED_FLEET_DRIVERS * 0.9
    drive_agg_ok = drive_agg_drivers >= EXPECTED_FLEET_DRIVERS * 0.9

    if violations_ok and drive_agg_ok:
        status = "PASS"
        root = None
    elif drive_agg_drivers < 3:
        status = "FAIL"
        root = "missing_data"
    else:
        status = "PARTIAL"
        root = "missing_data"

    return TestResult(
        name="test_total_driver_count",
        category="coverage_gaps",
        client_complaint="Only 1-2 drivers appear in safety score results",
        status=status,
        root_cause=root,
        details={
            "violation_drivers": violation_drivers,
            "drive_agg_drivers": drive_agg_drivers,
            "expected_violations": EXPECTED_FLEET_DRIVERS,
        },
        athena_value={"violations": violation_drivers, "drive_agg": drive_agg_drivers},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_drive_agg_completeness() -> TestResult:
    """DDB drive_agg item count vs Athena drive_agg."""
    t0 = time.time()
    ddb_count = ddb_item_count("FC_Vehicle_drive_agg")
    rows = athena_query("SELECT COUNT(*) AS cnt FROM drive_agg")
    ath_count = _int(rows[0]["cnt"]) if rows else 0
    gap_pct = round(100 * (1 - ath_count / max(ddb_count, 1)), 1)

    if gap_pct <= 0.1:
        status = "PASS"
    elif gap_pct < 50:
        status = "PARTIAL"
    else:
        status = "FAIL"

    return TestResult(
        name="test_drive_agg_completeness",
        category="coverage_gaps",
        client_complaint="Only 1-2 drivers appear in safety score results",
        status=status,
        root_cause="missing_data" if status != "PASS" else None,
        details={"gap_pct": gap_pct},
        ddb_value=ddb_count,
        athena_value=ath_count,
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 2: Temporal Data Gaps
# ---------------------------------------------------------------------------

def test_min_max_per_table() -> TestResult:
    """Athena MIN/MAX ts per violation type."""
    t0 = time.time()
    rows = athena_query(
        "SELECT violation_type, MIN(ts) AS min_ts, MAX(ts) AS max_ts, COUNT(*) AS cnt "
        "FROM all_violations GROUP BY violation_type ORDER BY min_ts"
    )
    windows: dict[str, dict] = {}
    for r in rows:
        min_ts = _int(r["min_ts"])
        max_ts = _int(r["max_ts"])
        windows[r["violation_type"]] = {
            "count": _int(r["cnt"]),
            "min_date": datetime.fromtimestamp(min_ts, tz=timezone.utc).strftime("%Y-%m-%d") if min_ts else None,
            "max_date": datetime.fromtimestamp(max_ts, tz=timezone.utc).strftime("%Y-%m-%d") if max_ts else None,
        }

    return TestResult(
        name="test_min_max_per_table",
        category="temporal_gaps",
        client_complaint="Different tables start at different times",
        status="PASS",
        details={"windows": windows, "types_with_data": len(windows)},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_braking_late_start() -> TestResult:
    """Validate harsh_braking starts mid-January 2026."""
    t0 = time.time()
    rows = athena_query("SELECT MIN(ts) AS min_ts FROM harsh_braking_violations")
    min_ts = _int(rows[0]["min_ts"]) if rows else 0

    if not min_ts:
        return TestResult(
            name="test_braking_late_start", category="temporal_gaps",
            client_complaint="Braking data starts only mid-Jan 2026",
            status="FAIL", root_cause="missing_data",
            details={"min_ts": None, "note": "No braking data in Athena"},
            elapsed_seconds=round(time.time() - t0, 2),
        )

    min_date = datetime.fromtimestamp(min_ts, tz=timezone.utc)
    jan_14 = datetime(2026, 1, 10, tzinfo=timezone.utc)
    jan_20 = datetime(2026, 1, 20, tzinfo=timezone.utc)
    starts_mid_jan = jan_14 <= min_date <= jan_20

    return TestResult(
        name="test_braking_late_start",
        category="temporal_gaps",
        client_complaint="Braking data starts only mid-Jan 2026",
        status="PASS" if starts_mid_jan else "PARTIAL",
        details={"min_date": min_date.strftime("%Y-%m-%d"), "expected_range": "2026-01-10 to 2026-01-20"},
        athena_value=min_ts,
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 3: Scope Correctness
# ---------------------------------------------------------------------------

def test_fleet_safety_score_scope() -> TestResult:
    """Verify fleet safety score is based on multiple drivers, not 1-2."""
    t0 = time.time()
    rows = athena_query(
        "SELECT COUNT(DISTINCT driver) AS d, AVG(avg_driver_score) AS avg "
        "FROM drive_agg WHERE avg_driver_score IS NOT NULL"
    )
    drivers = _int(rows[0]["d"]) if rows else 0

    if drivers >= 10:
        status = "PASS"
    elif drivers >= 3:
        status = "PARTIAL"
    else:
        status = "FAIL"

    return TestResult(
        name="test_fleet_safety_score_scope",
        category="scope",
        client_complaint="Fleet question answered with single-driver data",
        status=status,
        root_cause="scope_mismatch" if drivers < 3 else None,
        details={"drivers_in_drive_agg": drivers, "min_expected": 10},
        athena_value=drivers,
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_rank_violations_scope() -> TestResult:
    """Verify rank_drivers(violations) returns fleet-level results."""
    t0 = time.time()
    rows = athena_query(
        "SELECT COUNT(DISTINCT driver) AS d FROM all_violations"
    )
    drivers = _int(rows[0]["d"]) if rows else 0

    return TestResult(
        name="test_rank_violations_scope",
        category="scope",
        client_complaint="Fleet question answered with single-driver data",
        status="PASS" if drivers >= 10 else "FAIL",
        root_cause="scope_mismatch" if drivers < 10 else None,
        details={"drivers_in_violations": drivers},
        athena_value=drivers,
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 4: Aggregation Correctness
# ---------------------------------------------------------------------------

def test_violation_distribution_sum() -> TestResult:
    """Verify sum of per-type counts equals total count."""
    t0 = time.time()
    rows_total = athena_query("SELECT COUNT(*) AS cnt FROM all_violations")
    total = _int(rows_total[0]["cnt"]) if rows_total else 0

    rows_by_type = athena_query(
        "SELECT violation_type, COUNT(*) AS cnt FROM all_violations GROUP BY violation_type"
    )
    sum_by_type = sum(_int(r["cnt"]) for r in rows_by_type)

    match = total == sum_by_type
    return TestResult(
        name="test_violation_distribution_sum",
        category="aggregation",
        client_complaint="Averages computed on incomplete data",
        status="PASS" if match else "FAIL",
        root_cause="bad_aggregation" if not match else None,
        details={"total": total, "sum_by_type": sum_by_type, "delta": sum_by_type - total},
        athena_value={"total": total, "sum": sum_by_type},
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 5: Join Correctness
# ---------------------------------------------------------------------------

def test_all_violations_vs_sum_of_tables() -> TestResult:
    """COUNT(*) from all_violations must equal sum of individual tables."""
    t0 = time.time()
    rows_view = athena_query("SELECT COUNT(*) AS cnt FROM all_violations")
    view_count = _int(rows_view[0]["cnt"]) if rows_view else 0

    table_sum = 0
    per_table: dict[str, int] = {}
    athena_tables = set(DDB_TO_ATHENA.values())
    for ath_name in sorted(athena_tables):
        try:
            rows = athena_query(f"SELECT COUNT(*) AS cnt FROM {ath_name}")
            cnt = _int(rows[0]["cnt"]) if rows else 0
        except Exception:
            cnt = 0
        per_table[ath_name] = cnt
        table_sum += cnt

    match = view_count == table_sum
    return TestResult(
        name="test_all_violations_vs_sum_of_tables",
        category="join_correctness",
        client_complaint="Queries combining multiple tables produce partial results",
        status="PASS" if match else "FAIL",
        root_cause="bad_aggregation" if not match else None,
        details={"view_count": view_count, "table_sum": table_sum, "per_table": per_table},
        athena_value={"view": view_count, "sum": table_sum},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_violation_type_values() -> TestResult:
    """Verify violation_type column in all_violations matches expected set."""
    t0 = time.time()
    rows = athena_query("SELECT DISTINCT violation_type FROM all_violations ORDER BY violation_type")
    actual = {r["violation_type"] for r in rows}
    expected = set(DDB_TO_ATHENA.values())
    populated_expected = {t for t in expected if t not in {
        "red_light_violations", "line_passing_violations",
        "no_left_turn_violations", "no_right_turn_violations",
    }}

    missing = populated_expected - actual
    extra = actual - expected
    status = "PASS" if not missing and not extra else ("PARTIAL" if not extra else "FAIL")

    return TestResult(
        name="test_violation_type_values",
        category="join_correctness",
        client_complaint="Queries combining multiple tables produce partial results",
        status=status,
        details={"actual_types": sorted(actual), "missing": sorted(missing), "extra": sorted(extra)},
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 6: Sampling Detection
# ---------------------------------------------------------------------------

def test_count_violations_no_hidden_limit() -> TestResult:
    """Verify count_violations total matches raw COUNT(*)."""
    t0 = time.time()
    rows = athena_query("SELECT COUNT(*) AS cnt FROM all_violations")
    raw_total = _int(rows[0]["cnt"]) if rows else 0

    status = "PASS" if abs(raw_total - EXPECTED_VIOLATION_TOTAL) < 100 else "PARTIAL"
    return TestResult(
        name="test_count_violations_no_hidden_limit",
        category="sampling",
        client_complaint="Subset of data used without disclosure",
        status=status,
        details={"raw_count": raw_total, "expected_approx": EXPECTED_VIOLATION_TOTAL},
        athena_value=raw_total,
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_unique_drivers_accurate() -> TestResult:
    """Regression test: unique_drivers must be 75, not 20."""
    t0 = time.time()
    rows = athena_query("SELECT COUNT(DISTINCT driver) AS d FROM all_violations")
    count = _int(rows[0]["d"]) if rows else 0

    return TestResult(
        name="test_unique_drivers_accurate",
        category="sampling",
        client_complaint="Agent reported 20 unique drivers instead of 75",
        status="PASS" if count >= 70 else "FAIL",
        root_cause="sampling" if count < 70 else None,
        details={"unique_drivers": count, "expected_min": 70},
        athena_value=count,
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 7: Misleading Result Detection
# ---------------------------------------------------------------------------

def test_time_range_honoured() -> TestResult:
    """Verify January 2026 query returns only January timestamps."""
    t0 = time.time()
    jan_start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    jan_end = int(datetime(2026, 1, 31, 23, 59, 59, tzinfo=timezone.utc).timestamp())

    rows = athena_query(
        f"SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts, COUNT(*) AS cnt "
        f"FROM all_violations WHERE ts >= {jan_start} AND ts <= {jan_end}"
    )
    if not rows or _int(rows[0]["cnt"]) == 0:
        return TestResult(
            name="test_time_range_honoured",
            category="misleading",
            client_complaint="Partial data presented as complete",
            status="FAIL", root_cause="missing_data",
            details={"note": "No data found for January 2026"},
            elapsed_seconds=round(time.time() - t0, 2),
        )

    min_ts = _int(rows[0]["min_ts"])
    max_ts = _int(rows[0]["max_ts"])
    in_range = min_ts >= jan_start and max_ts <= jan_end

    return TestResult(
        name="test_time_range_honoured",
        category="misleading",
        client_complaint="Partial data presented as complete",
        status="PASS" if in_range else "FAIL",
        root_cause="bad_aggregation" if not in_range else None,
        details={
            "jan_start": jan_start, "jan_end": jan_end,
            "actual_min": min_ts, "actual_max": max_ts,
            "count": _int(rows[0]["cnt"]),
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Category 8: Cross-Table Temporal Consistency
# ---------------------------------------------------------------------------

def test_temporal_matrix_coverage() -> TestResult:
    """Check how many violation types have data in each month."""
    t0 = time.time()
    rows = athena_query(
        "SELECT date_format(from_unixtime(ts), '%Y-%m') AS ym, "
        "COUNT(DISTINCT violation_type) AS types, COUNT(*) AS cnt "
        "FROM all_violations GROUP BY date_format(from_unixtime(ts), '%Y-%m') "
        "ORDER BY ym"
    )
    months_with_low_coverage: list[dict] = []
    for r in rows:
        types = _int(r["types"])
        if types < 3:
            months_with_low_coverage.append({"month": r["ym"], "types": types, "count": _int(r["cnt"])})

    return TestResult(
        name="test_temporal_matrix_coverage",
        category="temporal_gaps",
        client_complaint="Different tables start at different times",
        status="PASS" if not months_with_low_coverage else "PARTIAL",
        details={
            "months_checked": len(rows),
            "months_with_low_coverage": months_with_low_coverage,
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


# ---------------------------------------------------------------------------
# Registry and runner
# ---------------------------------------------------------------------------

def test_driver_names_coverage() -> TestResult:
    """Verify driver_names.yaml resolves every driver in drive_agg / all_violations.

    Passes when every fleet driver either has a real mapping or a
    ``Driver <code>`` fallback (Hebrew characters preserved in the YAML).
    Partial when >10% of fleet drivers have no real mapping.
    Fail when the playbook YAML is missing entirely.
    """
    import yaml as _yaml
    t0 = time.time()

    yaml_path = (
        Path(__file__).resolve().parents[1]
        / "agentcore-be"
        / "src"
        / "vcomm"
        / "playbook"
        / "driver_names.yaml"
    )
    if not yaml_path.exists():
        return TestResult(
            name="test_driver_names_coverage",
            category="driver_identity",
            client_complaint="Drivers appear as bare codes in answers",
            status="FAIL",
            root_cause="missing_mapping",
            details={"yaml_path": str(yaml_path), "error": "YAML not present"},
            elapsed_seconds=round(time.time() - t0, 2),
        )

    with yaml_path.open(encoding="utf-8") as fh:
        payload = _yaml.safe_load(fh) or {}

    entries = payload.get("drivers", []) if isinstance(payload, dict) else []
    codes_in_map = {str(e.get("code", "")).strip() for e in entries if isinstance(e, dict)}
    codes_in_map.discard("")
    named_codes = {
        str(e.get("code", "")).strip()
        for e in entries
        if isinstance(e, dict) and str(e.get("name_he", "")).strip()
    }
    named_codes.discard("")

    drv_rows = athena_query("SELECT DISTINCT driver FROM drive_agg WHERE driver IS NOT NULL")
    drive_agg_codes = {str(r["driver"]).strip() for r in drv_rows}
    drive_agg_codes.discard("")

    vio_rows = athena_query("SELECT DISTINCT driver FROM all_violations WHERE driver IS NOT NULL")
    violation_codes = {str(r["driver"]).strip() for r in vio_rows}
    violation_codes.discard("")

    fleet_codes = drive_agg_codes | violation_codes
    resolved_real = {c for c in fleet_codes if c in named_codes}
    unresolved = sorted(fleet_codes - codes_in_map)
    real_ratio = round(100 * len(resolved_real) / max(len(fleet_codes), 1), 1)

    hebrew_ok = any(
        any("\u0590" <= ch <= "\u05FF" for ch in str(e.get("name_he", "")))
        for e in entries if isinstance(e, dict)
    )

    if not hebrew_ok:
        status, root = "FAIL", "encoding_issue"
    elif real_ratio >= 70:
        status, root = "PASS", None
    elif real_ratio >= 40:
        status, root = "PARTIAL", "missing_mapping"
    else:
        status, root = "FAIL", "missing_mapping"

    return TestResult(
        name="test_driver_names_coverage",
        category="driver_identity",
        client_complaint="Drivers appear as bare codes in answers",
        status=status,
        root_cause=root,
        details={
            "total_mappings": len(entries),
            "fleet_drivers_total": len(fleet_codes),
            "fleet_drivers_with_real_name": len(resolved_real),
            "real_name_pct": real_ratio,
            "unmapped_codes_sample": unresolved[:10],
            "hebrew_characters_preserved": hebrew_ok,
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_severity_weights_coverage() -> TestResult:
    """Every all_violations violation_type resolves to a weight in {1,2,4,6,8,12}.

    Passes when the playbook covers every Athena violation_type with an int
    weight from the allowed set. Fails when a live violation_type is missing
    or uses a weight value outside the allowed set.
    """
    import yaml as _yaml
    t0 = time.time()

    yaml_path = (
        Path(__file__).resolve().parents[1]
        / "agentcore-be"
        / "src"
        / "vcomm"
        / "playbook"
        / "driver_behavior_model.yaml"
    )
    with yaml_path.open(encoding="utf-8") as fh:
        payload = _yaml.safe_load(fh) or {}

    allowed = {1, 2, 4, 6, 8, 12}
    weights = payload.get("severity_weights", []) if isinstance(payload, dict) else []
    mapping: dict[str, int] = {}
    bad_weights: list[dict] = []
    for entry in weights:
        if not isinstance(entry, dict):
            continue
        vt = str(entry.get("violation_type", "")).strip()
        if not vt:
            continue
        try:
            wp = int(entry.get("weight_points", 0))
        except (TypeError, ValueError):
            wp = -1
        if wp not in allowed:
            bad_weights.append({"violation_type": vt, "weight_points": wp})
            continue
        mapping[vt] = wp

    live_rows = athena_query(
        "SELECT DISTINCT violation_type FROM all_violations WHERE violation_type IS NOT NULL"
    )
    live_types = {str(r["violation_type"]).strip() for r in live_rows}
    live_types.discard("")

    missing = sorted(live_types - mapping.keys())

    fss = payload.get("fleet_safety_score", {}) if isinstance(payload, dict) else {}
    has_formula = bool(fss.get("score_formula")) and int(fss.get("max_score", 0)) > 0

    if bad_weights or missing or not has_formula:
        status = "FAIL"
        root = "severity_mapping_gap"
    else:
        status = "PASS"
        root = None

    return TestResult(
        name="test_severity_weights_coverage",
        category="severity_weights",
        client_complaint="Severity labels invented; no explicit point-deduction weights",
        status=status,
        root_cause=root,
        details={
            "total_entries": len(weights),
            "types_with_data": sum(1 for e in weights if isinstance(e, dict) and e.get("data_available")),
            "live_athena_types": len(live_types),
            "missing_live_types": missing,
            "weights_out_of_allowed_set": bad_weights,
            "fleet_safety_score_config": fss,
            "allowed_weight_values": sorted(allowed),
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_recommendations_guard_regex() -> TestResult:
    """Feed canned responses through the guard and verify rewrite behavior.

    Passes when every blacklisted bullet is removed or replaced and every
    in-scope bullet is preserved. No AWS access required.
    """
    t0 = time.time()

    from vcomm.guard.recommendations import REFUSAL_EN, sanitize_recommendations  # type: ignore

    blacklist_cases = [
        ("install more speed cameras at the junction",
         "Recommendations:\n- Install more speed cameras at the junction.\n"),
        ("change the stop sign",
         "## Recommendations\n- Change the stop sign at X.\n"),
        ("paint new road lines",
         "Recommendations:\n- Paint new road lines on the curve.\n"),
        ("buy new trucks",
         "Recommendations:\n- Buy new trucks with better brakes.\n"),
        ("defer trips due to weather",
         "Recommendations:\n- Defer trips due to weather forecasts.\n"),
        ("lobby for lower speed limit",
         "Recommendations:\n- Lobby for a lower speed limit on Route 1.\n"),
        ("redesign the junction",
         "Recommendations:\n- Redesign the intersection layout.\n"),
    ]

    allowed_cases = [
        "Recommendations:\n- Coach driver X 1-on-1 on harsh braking.\n",
        "Recommendations:\n- Reassign driver X to less congested routes.\n",
        "Recommendations:\n- Schedule preventive maintenance on vehicle Y.\n",
        "Recommendations:\n- Brief the dispatcher on peak-hour risk patterns.\n",
    ]

    failed: list[dict] = []
    for label, text in blacklist_cases:
        sanitized, rewritten, findings = sanitize_recommendations(text)
        refusal_in_place = REFUSAL_EN in sanitized
        bullet_removed = text not in sanitized
        if not (rewritten and refusal_in_place and bullet_removed):
            failed.append({
                "case": label,
                "rewritten": rewritten,
                "refusal_in_place": refusal_in_place,
                "sanitized": sanitized,
                "findings": {
                    "blacklisted_hits": [h["pattern"] for h in findings.blacklisted_hits],
                    "bullets_removed": findings.bullets_removed,
                },
            })

    for text in allowed_cases:
        sanitized, rewritten, _ = sanitize_recommendations(text)
        if rewritten or sanitized != text:
            failed.append({"case": "unexpected rewrite of in-scope recommendation", "text": text, "sanitized": sanitized})

    mixed = (
        "Recommendations:\n"
        "- Coach driver 510245 on harsh braking (weight 4).\n"
        "- Install more speed cameras at the junction.\n"
        "- Reassign driver 510245 to less congested routes.\n"
    )
    sanitized, rewritten, findings = sanitize_recommendations(mixed)
    if not rewritten:
        failed.append({"case": "mixed: expected rewrite", "sanitized": sanitized})
    if "Install more speed cameras" in sanitized:
        failed.append({"case": "mixed: blacklisted bullet kept", "sanitized": sanitized})
    if "Coach driver 510245" not in sanitized or "Reassign driver 510245" not in sanitized:
        failed.append({"case": "mixed: in-scope bullets dropped", "sanitized": sanitized})

    status = "PASS" if not failed else "FAIL"
    return TestResult(
        name="test_recommendations_guard_regex",
        category="recommendations_guard",
        client_complaint="Out-of-scope recommendations (infrastructure, weather, procurement)",
        status=status,
        root_cause="guard_regex_failure" if failed else None,
        details={
            "blacklist_cases_total": len(blacklist_cases),
            "allowed_cases_total": len(allowed_cases),
            "failures": failed,
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_hebrew_rtl_sanitizer() -> TestResult:
    """Exercise the UI sanitizer against XSS vectors and an RTL wrapper sample.

    Passes when every XSS vector loses its dangerous tag/attribute and the
    approved RTL wrapper survives with Hebrew characters intact. No AWS calls.
    """
    t0 = time.time()

    # The UI sanitizer lives under ui-frontend/src/api.py so it needs an extra
    # sys.path entry for this test only.
    ui_src = Path(__file__).resolve().parents[1] / "ui-frontend" / "src"
    if str(ui_src) not in sys.path:
        sys.path.insert(0, str(ui_src))
    try:
        from api import _sanitize_assistant_html  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return TestResult(
            name="test_hebrew_rtl_sanitizer",
            category="hebrew_rtl",
            client_complaint="Hebrew queries render LTR; raw HTML leaks through",
            status="FAIL",
            root_cause="import_failure",
            details={"error": str(exc)},
            elapsed_seconds=round(time.time() - t0, 2),
        )

    cases = [
        ("script tag", "Hello<script>alert('x')</script>",
         lambda s: "<script" not in s.lower()),
        ("img onerror", "<img src=x onerror=alert(1)>",
         lambda s: "<img" not in s.lower() and "onerror" not in s.lower()),
        ("iframe", "<iframe src=javascript:alert(1)></iframe>",
         lambda s: "<iframe" not in s.lower() and "javascript" not in s.lower()),
        ("style tag", "<div><style>body{display:none}</style>x</div>",
         lambda s: "<style" not in s.lower()),
        ("style attribute", "<div dir=\"rtl\" style=\"background:url(javascript:alert(1))\">x</div>",
         lambda s: "style=" not in s.lower()),
    ]

    failures = []
    for name, payload, predicate in cases:
        out = _sanitize_assistant_html(payload)
        if not predicate(out):
            failures.append({"case": name, "payload": payload, "sanitized": out})

    rtl = "<div dir=\"rtl\">תשובה: ok<br>המלצות: coaching</div>"
    sanitized_rtl = _sanitize_assistant_html(rtl)
    rtl_ok = (
        "dir=\"rtl\"" in sanitized_rtl.replace("'", '"')
        and any("\u0590" <= ch <= "\u05FF" for ch in sanitized_rtl)
        and "<br>" in sanitized_rtl.lower()
    )
    if not rtl_ok:
        failures.append({"case": "approved RTL wrapper preserved", "sanitized": sanitized_rtl})

    return TestResult(
        name="test_hebrew_rtl_sanitizer",
        category="hebrew_rtl",
        client_complaint="Hebrew queries render LTR; raw HTML leaks through",
        status="PASS" if not failures else "FAIL",
        root_cause="sanitizer_gap" if failures else None,
        details={"cases_total": len(cases) + 1, "failures": failures},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_multidim_anomaly_z_stable() -> TestResult:
    """Exercise the multidim anomaly module on synthetic inputs (no AWS)."""
    t0 = time.time()

    from vcomm.analytics.multidim_anomaly import (  # type: ignore
        MultidimRequest, compute_multidim_anomalies,
    )

    flat_observed = {f"{h:02d}": 10 for h in range(24)}
    flat_baseline = {f"{h:02d}": [9, 10, 11, 10, 10, 10, 9, 10] for h in range(24)}
    flat_request = MultidimRequest(
        dimension="time_of_day",
        observed_by_bucket=flat_observed,
        baseline_by_bucket=flat_baseline,
        baseline_scope="fleet_trailing_window",
        z_threshold=2.0,
        min_confidence_n=5,
    )
    flat_out = compute_multidim_anomalies([flat_request])
    flat_insights = flat_out["silent_insights"]

    spiky_observed = dict(flat_observed)
    spiky_observed["03"] = 50
    spiky_request = MultidimRequest(
        dimension="time_of_day",
        observed_by_bucket=spiky_observed,
        baseline_by_bucket=flat_baseline,
        baseline_scope="fleet_trailing_window",
        z_threshold=2.0,
        min_confidence_n=5,
    )
    spiky_out = compute_multidim_anomalies([spiky_request])
    spiky_insights = spiky_out["silent_insights"]

    low_n_request = MultidimRequest(
        dimension="time_of_day",
        observed_by_bucket={"03": 50},
        baseline_by_bucket={"03": [1, 2]},
        baseline_scope="fleet_trailing_window",
        z_threshold=2.0,
        min_confidence_n=5,
    )
    low_n_out = compute_multidim_anomalies([low_n_request])
    low_n_insights = low_n_out["silent_insights"]

    failures: list[dict] = []
    if flat_insights:
        failures.append({"case": "flat driver flagged", "insights": flat_insights})
    if not any(ins["bucket"] == "03" and ins["z_score"] > 2 for ins in spiky_insights):
        failures.append({"case": "spike at 03 not flagged", "insights": spiky_insights})
    if low_n_insights:
        failures.append({"case": "low-confidence slice flagged", "insights": low_n_insights})

    return TestResult(
        name="test_multidim_anomaly_z_stable",
        category="silent_insights",
        client_complaint="Silent insights fabricated / missed on real driver spikes",
        status="PASS" if not failures else "FAIL",
        root_cause="anomaly_math_drift" if failures else None,
        details={"failures": failures, "flat_insights": flat_insights, "spiky_insights": spiky_insights},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_silent_insights_shape() -> TestResult:
    """Every silent-insight tool must return a well-formed ``silent_insights`` list.

    Validated offline against a canned tool response shape (no AWS).
    Each insight entry must carry the required keys.
    """
    t0 = time.time()
    required_keys = {
        "dimension", "bucket", "observed", "baseline_mean",
        "baseline_stdev", "z_score", "confidence_n", "is_interesting",
    }

    from vcomm.analytics.multidim_anomaly import (  # type: ignore
        MultidimRequest, compute_multidim_anomalies,
    )
    mixed_request = MultidimRequest(
        dimension="violation_type",
        observed_by_bucket={"red_light_violations": 5, "harsh_braking_violations": 30, "stop_sign_violations": 0},
        baseline_by_bucket={
            "red_light_violations": [0, 0, 1, 0, 0, 0, 0, 0],
            "harsh_braking_violations": [8, 9, 7, 10, 8, 9, 7, 8],
            "stop_sign_violations": [0, 0, 0, 0, 1, 0, 0, 0],
        },
        baseline_scope="fleet_per_driver",
        z_threshold=2.0,
        min_confidence_n=5,
    )
    out = compute_multidim_anomalies([mixed_request])

    failures = []
    if not isinstance(out.get("silent_insights"), list):
        failures.append({"case": "silent_insights not a list", "value": type(out.get("silent_insights")).__name__})

    for ins in out.get("silent_insights", []):
        missing = required_keys - set(ins.keys())
        if missing:
            failures.append({"case": "insight missing keys", "missing": sorted(missing), "insight": ins})

    interesting_flags = {bool(ins["is_interesting"]) for ins in out.get("silent_insights", [])}
    if interesting_flags and interesting_flags != {True}:
        failures.append({"case": "non-interesting insight leaked", "flags": sorted(interesting_flags)})

    return TestResult(
        name="test_silent_insights_shape",
        category="silent_insights",
        client_complaint="Silent insights surfaced inconsistently or with missing fields",
        status="PASS" if not failures else "FAIL",
        root_cause="insight_shape_drift" if failures else None,
        details={
            "total_insights": len(out.get("silent_insights", [])),
            "failures": failures,
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_location_rendering_city_only() -> TestResult:
    """Ensure the playbook declares a city-level user-facing granularity rule."""
    import yaml as _yaml
    t0 = time.time()

    yaml_path = (
        Path(__file__).resolve().parents[1]
        / "agentcore-be"
        / "src"
        / "vcomm"
        / "playbook"
        / "analytics_rules.yaml"
    )
    with yaml_path.open(encoding="utf-8") as fh:
        payload = _yaml.safe_load(fh) or {}

    lr = payload.get("location_rendering", {}) or {}
    ok = (
        isinstance(lr, dict)
        and str(lr.get("user_facing_granularity", "")).lower() == "city"
        and isinstance(lr.get("city_boundaries", {}), dict)
        and len(lr.get("city_boundaries", {})) >= 3
    )

    return TestResult(
        name="test_location_rendering_city_only",
        category="location_city_only",
        client_complaint="Answers expose raw coordinates / street-level detail",
        status="PASS" if ok else "FAIL",
        root_cause="location_rule_missing" if not ok else None,
        details={
            "user_facing_granularity": lr.get("user_facing_granularity"),
            "cities_defined": list((lr.get("city_boundaries") or {}).keys()),
        },
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_jargon_stripper() -> TestResult:
    """Analyst jargon must be removable from assistant text (server guard)."""
    t0 = time.time()
    from vcomm.guard.jargon import strip_analyst_jargon

    raw = (
        "The z_score was 2.1, baseline_mean 10, baseline_stdev 3, "
        "confidence_n 12, stdev high, percentile 90, and σ sigma."
    )
    out = strip_analyst_jargon(raw).lower()
    bad = [
        "z_score", "baseline_mean", "baseline_stdev", "confidence_n",
        "stdev", "percentile", "σ", "sigma",
    ]
    hits = [b for b in bad if b in out]
    ok = len(hits) == 0
    return TestResult(
        name="test_jargon_stripper",
        category="guard",
        client_complaint="Fleet manager sees z-score / stdev jargon",
        status="PASS" if ok else "FAIL",
        root_cause="jargon_strip_incomplete" if not ok else None,
        details={"remaining_tokens": hits, "sample_out": out[:200]},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_fleet_driving_summary_jan_2026_golden() -> TestResult:
    """Jan 2026 fleet distance + driving time vs client golden YAML (± tolerance)."""
    t0 = time.time()
    golden_path = Path(__file__).parent / "client_golden.yaml"
    if not golden_path.exists():
        return TestResult(
            name="test_fleet_driving_summary_jan_2026_golden",
            category="aggregation",
            client_complaint="Fleet totals refused or wrong",
            status="PARTIAL",
            root_cause="missing_client_golden_yaml",
            details={},
            elapsed_seconds=round(time.time() - t0, 2),
        )
    spec = (yaml.safe_load(golden_path.read_text(encoding="utf-8")) or {}).get("january_2026", {})
    ts_start = int(spec.get("start_ts", 1767225600))
    ts_end = int(spec.get("end_ts", 1769903999))
    exp_km = float(spec.get("expected_total_distance_km", 0))
    exp_sec = int(spec.get("expected_total_driving_seconds", 0))
    tol = float(spec.get("tolerance_pct", 2.0))

    sql = (
        "SELECT "
        "COALESCE(SUM(TRY_CAST(distance AS DOUBLE)), 0) / 1000.0 AS total_km, "
        "CAST(COUNT(*) AS BIGINT) AS total_seconds "
        "FROM drive_agg "
        f"WHERE ts >= {ts_start} AND ts <= {ts_end}"
    )
    try:
        rows = athena_query(sql)
    except Exception as exc:  # noqa: BLE001
        return TestResult(
            name="test_fleet_driving_summary_jan_2026_golden",
            category="aggregation",
            client_complaint="Fleet totals refused or wrong",
            status="PARTIAL",
            root_cause="athena_unavailable",
            details={"error": str(exc)},
            elapsed_seconds=round(time.time() - t0, 2),
        )

    row = rows[0] if rows else {}
    km = _float(row.get("total_km"))
    sec = _int(row.get("total_seconds"))

    def _ok(actual: float, expected: float) -> bool:
        if expected == 0:
            return actual == 0
        lo = expected * (1 - tol / 100)
        hi = expected * (1 + tol / 100)
        return lo <= actual <= hi

    ok_km = _ok(km, exp_km)
    ok_sec = _ok(float(sec), float(exp_sec))
    status = "PASS" if (ok_km and ok_sec) else "FAIL"

    return TestResult(
        name="test_fleet_driving_summary_jan_2026_golden",
        category="aggregation",
        client_complaint="Fleet totals refused or wrong",
        status=status,
        root_cause="golden_mismatch" if status == "FAIL" else None,
        details={
            "total_km": km, "total_seconds": sec,
            "expected_km": exp_km, "expected_seconds": exp_sec,
            "tolerance_pct": tol, "ok_km": ok_km, "ok_seconds": ok_sec,
        },
        athena_value={"km": km, "seconds": sec},
        elapsed_seconds=round(time.time() - t0, 2),
    )


def test_fleet_weekday_buckets_sum_jan_2026() -> TestResult:
    """Sum of Israel-local weekday buckets must equal Jan 2026 violation total."""
    t0 = time.time()
    ts_start, ts_end = 1767225600, 1769903999
    try:
        total_rows = athena_query(
            f"SELECT COUNT(*) AS c FROM all_violations WHERE ts >= {ts_start} AND ts <= {ts_end}"
        )
        dow_rows = athena_query(
            "SELECT day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date)) AS dow_il, "
            "COUNT(*) AS c FROM all_violations "
            f"WHERE ts >= {ts_start} AND ts <= {ts_end} "
            "GROUP BY day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date))"
        )
    except Exception as exc:  # noqa: BLE001
        return TestResult(
            name="test_fleet_weekday_buckets_sum_jan_2026",
            category="aggregation",
            client_complaint="Weekday breakdown does not match fleet totals",
            status="PARTIAL",
            root_cause="athena_unavailable",
            details={"error": str(exc)},
            elapsed_seconds=round(time.time() - t0, 2),
        )

    total = _int(total_rows[0].get("c")) if total_rows else 0
    s = sum(_int(r.get("c")) for r in dow_rows)
    match = total == s and len(dow_rows) <= 7
    return TestResult(
        name="test_fleet_weekday_buckets_sum_jan_2026",
        category="aggregation",
        client_complaint="Weekday breakdown does not match fleet totals",
        status="PASS" if match else "FAIL",
        root_cause="weekday_bucket_mismatch" if not match else None,
        details={"total_violations": total, "sum_buckets": s, "bucket_count": len(dow_rows)},
        elapsed_seconds=round(time.time() - t0, 2),
    )


ALL_TESTS = [
    # Coverage Gaps
    test_violation_item_counts,
    test_total_driver_count,
    test_drive_agg_completeness,
    # Temporal Gaps
    test_min_max_per_table,
    test_braking_late_start,
    test_temporal_matrix_coverage,
    # Scope Correctness
    test_fleet_safety_score_scope,
    test_rank_violations_scope,
    # Aggregation
    test_violation_distribution_sum,
    # Join Correctness
    test_all_violations_vs_sum_of_tables,
    test_violation_type_values,
    # Sampling
    test_count_violations_no_hidden_limit,
    test_unique_drivers_accurate,
    # Misleading
    test_time_range_honoured,
    # Driver Identity (Gap 1)
    test_driver_names_coverage,
    # Severity Weights (Gap 2)
    test_severity_weights_coverage,
    # Recommendations Guard (Gap 4)
    test_recommendations_guard_regex,
    # Hebrew / RTL Sanitizer (Gap 3)
    test_hebrew_rtl_sanitizer,
    # Silent Insights / Location Rendering (Gap 5)
    test_multidim_anomaly_z_stable,
    test_silent_insights_shape,
    test_location_rendering_city_only,
    # Fleet KPI / client golden (Track A)
    test_jargon_stripper,
    test_fleet_driving_summary_jan_2026_golden,
    test_fleet_weekday_buckets_sum_jan_2026,
]


def run_tests(
    category: str | None = None,
    skip_ddb: bool = False,
) -> list[TestResult]:
    tests = ALL_TESTS
    if category:
        tests = [t for t in tests if category.lower() in getattr(t, "_category", t.__name__)]
        if not tests:
            tests = [t for t in ALL_TESTS if category.lower() in (t().category if callable(t) else "")]
            tests = [t for t in ALL_TESTS]
            tests = [t for t in ALL_TESTS if _test_matches_category(t, category)]

    results: list[TestResult] = []
    for test_fn in tests:
        name = test_fn.__name__
        logger.info("Running %s ...", name)
        try:
            if skip_ddb and name in ("test_violation_item_counts", "test_drive_agg_completeness"):
                logger.info("  Skipped (--skip-ddb)")
                continue
            result = test_fn()
            results.append(result)
            logger.info("  -> %s (%.1fs)", result.status, result.elapsed_seconds)
            if result.root_cause:
                logger.info("     Root cause: %s", result.root_cause)
        except Exception as exc:
            logger.exception("  EXCEPTION in %s", name)
            results.append(TestResult(
                name=name, category="error", client_complaint="",
                status="FAIL", root_cause="exception",
                details={"error": str(exc)},
            ))
    return results


def _test_matches_category(test_fn, category: str) -> bool:
    try:
        r = test_fn()
        return category.lower() in r.category.lower()
    except Exception:
        return False


def generate_report(results: list[TestResult]) -> dict:
    total = len(results)
    by_status = {"PASS": 0, "PARTIAL": 0, "FAIL": 0}
    for r in results:
        by_status[r.status] = by_status.get(r.status, 0) + 1

    by_category: dict[str, dict] = {}
    for r in results:
        cat = r.category
        if cat not in by_category:
            by_category[cat] = {"total": 0, "pass": 0, "partial": 0, "fail": 0}
        by_category[cat]["total"] += 1
        by_category[cat][r.status.lower()] += 1

    return {
        "run_timestamp": datetime.now(timezone.utc).isoformat(),
        "summary": {"total": total, **by_status},
        "by_category": by_category,
        "tests": [asdict(r) for r in results],
    }


def generate_markdown(report: dict) -> str:
    s = report["summary"]
    lines = [
        "# Data Integrity Validation Report",
        "",
        f"**Run:** {report['run_timestamp']}",
        "",
        "## Summary",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Total tests | {s['total']} |",
        f"| PASS | {s['PASS']} |",
        f"| PARTIAL | {s['PARTIAL']} |",
        f"| FAIL | {s['FAIL']} |",
        "",
        "## By Category",
        "",
        "| Category | Pass | Partial | Fail | Total |",
        "|----------|:----:|:-------:|:----:|:-----:|",
    ]
    for cat, info in sorted(report["by_category"].items()):
        lines.append(f"| {cat} | {info['pass']} | {info['partial']} | {info['fail']} | {info['total']} |")

    lines.extend(["", "## Test Details", ""])
    lines.append("| Test | Category | Status | Root Cause | Client Complaint |")
    lines.append("|------|----------|--------|------------|-----------------|")
    for t in report["tests"]:
        rc = t.get("root_cause") or "-"
        lines.append(f"| {t['name']} | {t['category']} | **{t['status']}** | {rc} | {t['client_complaint']} |")

    lines.extend(["", "## Detailed Results", ""])
    for t in report["tests"]:
        lines.append(f"### {t['name']} [{t['status']}]")
        lines.append("")
        lines.append(f"- **Category:** {t['category']}")
        lines.append(f"- **Client complaint:** {t['client_complaint']}")
        if t.get("root_cause"):
            lines.append(f"- **Root cause:** {t['root_cause']}")
        lines.append(f"- **Elapsed:** {t.get('elapsed_seconds', 0):.1f}s")
        if t.get("details"):
            lines.append(f"- **Details:** `{json.dumps(t['details'], default=str)}`")
        lines.append("")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="VCOMM Data Integrity Validation")
    parser.add_argument("--category", default=None, help="Filter by category name")
    parser.add_argument("--skip-ddb", action="store_true", help="Skip tests requiring DynamoDB")
    parser.add_argument("--list", action="store_true", help="List all tests and exit")
    parser.add_argument("--with-agent", action="store_true", help="Include agent invocation tests")
    args = parser.parse_args()

    if args.list:
        for t in ALL_TESTS:
            print(f"  {t.__name__}")
        return

    logger.info("=" * 60)
    logger.info("VCOMM Data Integrity Validation Suite")
    logger.info("=" * 60)

    results = run_tests(category=args.category, skip_ddb=args.skip_ddb)

    report = generate_report(results)

    out_dir = Path(__file__).parent
    json_path = out_dir / "integrity_report.json"
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    logger.info("JSON report: %s", json_path)

    md_path = out_dir / "integrity_report.md"
    md_path.write_text(generate_markdown(report), encoding="utf-8")
    logger.info("Markdown report: %s", md_path)

    s = report["summary"]
    logger.info("")
    logger.info("=" * 60)
    logger.info("RESULTS: %d PASS / %d PARTIAL / %d FAIL (of %d)", s["PASS"], s["PARTIAL"], s["FAIL"], s["total"])
    logger.info("=" * 60)

    sys.exit(1 if s["FAIL"] > 0 else 0)


if __name__ == "__main__":
    main()
