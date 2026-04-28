"""Live verification of Jan 2026 fleet totals against client-supplied numbers.

Compares:
  - fleet_monthly_kpi['2026-01']  (CTAS lookup, fast)
  - get_fleet_driving_summary equivalent SQL (per-trip aggregation, ad-hoc)

Expected (from client): 26,171 km, 627h 35m (= 2,259,300 sec).
"""
from __future__ import annotations

import io
import sys
import time

import boto3

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

REGION = "us-east-1"
DB = "vcomm_analytics"
WG = "vcomm-analytics"

EXPECTED_KM = 26171.0
EXPECTED_SEC = 627 * 3600 + 35 * 60  # 2,259,300


def run(sql: str, athena, label: str) -> list[dict[str, str]]:
    print(f"-- {label}")
    r = athena.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": DB},
        WorkGroup=WG,
    )
    qid = r["QueryExecutionId"]
    while True:
        st = athena.get_query_execution(QueryExecutionId=qid)
        s = st["QueryExecution"]["Status"]["State"]
        if s == "SUCCEEDED":
            stats = st["QueryExecution"].get("Statistics", {})
            print(f"   ok scanned={stats.get('DataScannedInBytes', 0)} bytes "
                  f"elapsed_ms={stats.get('EngineExecutionTimeInMillis', 0)}")
            break
        if s in ("FAILED", "CANCELLED"):
            raise SystemExit(f"{s}: {st['QueryExecution']['Status'].get('StateChangeReason', '?')}")
        time.sleep(1)
    res = athena.get_query_results(QueryExecutionId=qid, MaxResults=20)
    rows = res["ResultSet"]["Rows"]
    if not rows:
        return []
    header = [c.get("VarCharValue", f"c{i}") for i, c in enumerate(rows[0]["Data"])]
    return [
        dict(zip(header, [c.get("VarCharValue", "") for c in r["Data"]]))
        for r in rows[1:]
    ]


def fmt_hms(sec: int) -> str:
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


def pct_delta(actual: float, expected: float) -> float:
    if expected == 0:
        return 0.0
    return (actual - expected) / expected * 100.0


def main() -> int:
    sess = boto3.Session(profile_name="corp-ai-sandbox-devops", region_name=REGION)
    athena = sess.client("athena")

    print("\n[1] CTAS lookup: fleet_monthly_kpi['2026-01']")
    rows = run(
        "SELECT year_month, total_km, total_seconds, trips, active_drivers "
        "FROM fleet_monthly_kpi WHERE year_month = '2026-01'",
        athena, "fleet_monthly_kpi 2026-01",
    )
    print("  ", rows)

    if rows:
        km = float(rows[0]["total_km"])
        sec = int(float(rows[0]["total_seconds"]))
        print(f"  total_km        = {km:,.1f} (expected {EXPECTED_KM:,.1f})  delta {pct_delta(km, EXPECTED_KM):+.2f}%")
        print(f"  total_seconds   = {sec:,} ({fmt_hms(sec)})  expected {EXPECTED_SEC:,} ({fmt_hms(EXPECTED_SEC)})  delta {pct_delta(sec, EXPECTED_SEC):+.2f}%")
        print(f"  trips           = {rows[0]['trips']}")
        print(f"  active_drivers  = {rows[0]['active_drivers']}")

    print("\n[2] Ad-hoc per-trip aggregation (matches get_fleet_driving_summary)")
    ts_start, ts_end = 1767225600, 1769903999
    rows2 = run(
        f"""
SELECT
  COALESCE(SUM(TRY_CAST(distance AS DOUBLE)), 0) / 1000.0 AS total_km,
  CAST(COUNT(*) AS BIGINT) AS total_seconds,
  COUNT(DISTINCT (driver, drive_uuid)) AS trips,
  COUNT(DISTINCT driver) AS active_drivers
FROM drive_agg
WHERE ts >= {ts_start} AND ts <= {ts_end}
""".strip(),
        athena, "drive_agg ad-hoc (COUNT rows = seconds)",
    )
    print("  ", rows2)
    if rows2:
        km2 = float(rows2[0]["total_km"])
        sec2 = int(float(rows2[0]["total_seconds"]))
        print(f"  total_km        = {km2:,.1f}  delta {pct_delta(km2, EXPECTED_KM):+.2f}%")
        print(f"  total_seconds   = {sec2:,} ({fmt_hms(sec2)})  delta {pct_delta(sec2, EXPECTED_SEC):+.2f}%")

    print("\n[3] Israel-local weekday breakdown (Jan 2026)")
    rows3 = run(
        f"""
SELECT day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date)) AS dow_il,
       COUNT(*) AS cnt
FROM all_violations
WHERE ts >= {ts_start} AND ts <= {ts_end}
GROUP BY day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date))
ORDER BY dow_il
""".strip(),
        athena, "weekday_breakdown",
    )
    total_w = 0
    for r in rows3:
        total_w += int(r["cnt"])
        print(f"  dow_il={r['dow_il']}  count={r['cnt']}")
    print(f"  SUM weekday buckets = {total_w}")

    rows4 = run(
        f"SELECT COUNT(*) AS c FROM all_violations WHERE ts >= {ts_start} AND ts <= {ts_end}",
        athena, "all_violations total",
    )
    total_a = int(rows4[0]["c"]) if rows4 else 0
    print(f"  all_violations total = {total_a}")
    print(f"  weekday sum == total ? {'YES' if total_w == total_a else 'NO'}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
