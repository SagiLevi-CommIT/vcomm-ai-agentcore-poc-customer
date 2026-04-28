"""Cold-cache latency probe for monthly-grain fleet Athena queries (Track B6).

Skips when AWS credentials are unavailable. Expects each query < 90s (ALB-safe);
tune ATHENA_DRIVE_AGG_TIMEOUT_SEC for stricter budgets once Parquet KPIs land.

Usage:
  .venv\\Scripts\\python validation\\test_fleet_tool_latency.py
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "agentcore-be" / "src"))

# January 2026 (UTC boundaries used by convert_date_to_timestamps)
TS_START = 1767225600
TS_END = 1769903999
BUDGET_SEC = float(os.environ.get("FLEET_TOOL_LATENCY_BUDGET_SEC", "90"))


def _timed(sql: str) -> tuple[float, int]:
    from vcomm.db.athena import run_query_with_meta

    t0 = time.perf_counter()
    qr = run_query_with_meta(sql, timeout=int(BUDGET_SEC) + 30)
    elapsed = time.perf_counter() - t0
    rows = len(qr.rows)
    return elapsed, rows


def main() -> int:
    if not os.environ.get("AWS_PROFILE") and not os.environ.get("AWS_ACCESS_KEY_ID"):
        print("SKIP: no AWS credentials")
        return 0

    sql_drive = (
        "WITH per_trip AS ( "
        "SELECT driver, drive_uuid, "
        "MAX(COALESCE(TRY_CAST(total_distance AS DOUBLE), 0)) AS dist_km, "
        "MAX(COALESCE(TRY_CAST(total_time AS BIGINT), 0)) AS dur_sec "
        "FROM drive_agg "
        f"WHERE ts >= {TS_START} AND ts <= {TS_END} AND drive_uuid IS NOT NULL "
        "GROUP BY driver, drive_uuid "
        ") SELECT COUNT(*) AS n FROM per_trip"
    )
    sql_viol = (
        f"SELECT COUNT(*) AS n FROM all_violations WHERE ts >= {TS_START} AND ts <= {TS_END}"
    )

    failures = []
    for label, sql in (("drive_agg_monthly_slice", sql_drive), ("violations_monthly_slice", sql_viol)):
        elapsed, rows = _timed(sql)
        print(f"{label}: {elapsed:.1f}s rows={rows} budget={BUDGET_SEC}s")
        if elapsed > BUDGET_SEC:
            failures.append((label, elapsed))

    if failures:
        print("FAIL:", failures)
        return 1
    print("PASS: all queries within budget")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
