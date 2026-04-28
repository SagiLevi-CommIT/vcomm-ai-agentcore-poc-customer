"""Client golden-number checks (YAML-driven). Run in CI with AWS credentials.

Usage:
  .venv\\Scripts\\python validation\\client_golden_suite.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "agentcore-be" / "src"))

from vcomm.db.athena import run_query  # noqa: E402


def _load_golden() -> dict:
    p = Path(__file__).parent / "client_golden.yaml"
    with p.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _within_pct(actual: float, expected: float, tol_pct: float) -> bool:
    if expected == 0:
        return actual == 0
    lo = expected * (1 - tol_pct / 100)
    hi = expected * (1 + tol_pct / 100)
    return lo <= actual <= hi


def main() -> int:
    if not os.environ.get("AWS_PROFILE") and not os.environ.get("AWS_ACCESS_KEY_ID"):
        print("SKIP: no AWS credentials (set AWS_PROFILE)")
        return 0

    spec = _load_golden().get("january_2026", {})
    ts_start = int(spec["start_ts"])
    ts_end = int(spec["end_ts"])
    exp_km = float(spec["expected_total_distance_km"])
    exp_sec = int(spec["expected_total_driving_seconds"])
    tol = float(spec.get("tolerance_pct", 2.0))

    sql = (
        "SELECT "
        "COALESCE(SUM(TRY_CAST(distance AS DOUBLE)), 0) / 1000.0 AS total_km, "
        "CAST(COUNT(*) AS BIGINT) AS total_seconds "
        "FROM drive_agg "
        f"WHERE ts >= {ts_start} AND ts <= {ts_end}"
    )
    t0 = time.time()
    rows = run_query(sql, timeout=300)
    elapsed = time.time() - t0
    row = rows[0] if rows else {}
    km = float(row.get("total_km", 0) or 0)
    sec = int(float(row.get("total_seconds", 0) or 0))

    ok_km = _within_pct(km, exp_km, tol)
    ok_sec = _within_pct(sec, float(exp_sec), tol)
    print(json.dumps({
        "total_km": km,
        "total_seconds": sec,
        "expected_km": exp_km,
        "expected_seconds": exp_sec,
        "within_tolerance_km": ok_km,
        "within_tolerance_seconds": ok_sec,
        "elapsed_seconds": round(elapsed, 2),
    }, indent=2))

    return 0 if (ok_km and ok_sec) else 1


if __name__ == "__main__":
    raise SystemExit(main())
