"""Probe alternative distance/duration aggregations for Jan 2026."""
from __future__ import annotations

import io
import sys
import time

import boto3

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

REGION = "us-east-1"
DB = "vcomm_analytics"
WG = "vcomm-analytics"
TS_START, TS_END = 1767225600, 1769903999


def run(athena, sql: str, label: str) -> list[dict[str, str]]:
    print(f"-- {label}")
    r = athena.start_query_execution(
        QueryString=sql, QueryExecutionContext={"Database": DB}, WorkGroup=WG,
    )
    qid = r["QueryExecutionId"]
    while True:
        st = athena.get_query_execution(QueryExecutionId=qid)
        s = st["QueryExecution"]["Status"]["State"]
        if s == "SUCCEEDED":
            stats = st["QueryExecution"].get("Statistics", {})
            print(f"   ok scanned={stats.get('DataScannedInBytes', 0):,}b "
                  f"elapsed_ms={stats.get('EngineExecutionTimeInMillis', 0)}")
            break
        if s in ("FAILED", "CANCELLED"):
            raise SystemExit(f"{s}: {st['QueryExecution']['Status'].get('StateChangeReason', '?')}")
        time.sleep(1)
    res = athena.get_query_results(QueryExecutionId=qid, MaxResults=50)
    rows = res["ResultSet"]["Rows"]
    if not rows:
        return []
    header = [c.get("VarCharValue", f"c{i}") for i, c in enumerate(rows[0]["Data"])]
    return [
        dict(zip(header, [c.get("VarCharValue", "") for c in r["Data"]]))
        for r in rows[1:]
    ]


def main() -> int:
    sess = boto3.Session(profile_name="corp-ai-sandbox-devops", region_name=REGION)
    athena = sess.client("athena")

    print("\n[A] SUM(distance), SUM(time_diff), COUNT(*) for Jan 2026 (compare duration methods)")
    rows = run(athena, f"""
SELECT
  COALESCE(SUM(TRY_CAST(distance AS DOUBLE)), 0) AS sum_distance_per_sec,
  COALESCE(SUM(TRY_CAST(time_diff AS DOUBLE)), 0) AS sum_time_diff,
  COUNT(*) AS rows_in_range,
  COUNT(DISTINCT driver) AS active_drivers,
  COUNT(DISTINCT drive_uuid) AS distinct_uuids,
  COUNT(DISTINCT (driver, drive_uuid)) AS distinct_trips
FROM drive_agg
WHERE ts >= {TS_START} AND ts <= {TS_END}
""", "per-second sum")
    print("  ", rows)

    print("\n[B] Per-trip MAX(total_distance) summed (current implementation)")
    rows = run(athena, f"""
WITH per_trip AS (
  SELECT driver, drive_uuid,
         MAX(TRY_CAST(total_distance AS DOUBLE)) AS dist_km,
         MAX(TRY_CAST(total_time AS BIGINT)) AS dur_sec
  FROM drive_agg
  WHERE ts >= {TS_START} AND ts <= {TS_END} AND drive_uuid IS NOT NULL
  GROUP BY driver, drive_uuid
)
SELECT SUM(dist_km) km, SUM(dur_sec) sec, COUNT(*) trips, COUNT(DISTINCT driver) drivers
FROM per_trip
""", "MAX per trip")
    print("  ", rows)

    print("\n[C] Per-trip with no drive_uuid filter (include orphan rows)")
    rows = run(athena, f"""
WITH per_trip AS (
  SELECT driver, drive_uuid,
         MAX(TRY_CAST(total_distance AS DOUBLE)) AS dist_km,
         MAX(TRY_CAST(total_time AS BIGINT)) AS dur_sec
  FROM drive_agg
  WHERE ts >= {TS_START} AND ts <= {TS_END}
  GROUP BY driver, drive_uuid
)
SELECT SUM(dist_km) km, SUM(dur_sec) sec, COUNT(*) trips, COUNT(DISTINCT driver) drivers
FROM per_trip
""", "MAX per trip (incl null uuid)")
    print("  ", rows)

    print("\n[D] Drivers active in ANY table during Jan 2026 (sanity)")
    rows = run(athena, f"""
SELECT COUNT(DISTINCT driver) AS drivers_in_drive_agg
FROM drive_agg WHERE ts >= {TS_START} AND ts <= {TS_END}
""", "drive_agg drivers")
    print("  ", rows)
    rows = run(athena, f"""
SELECT COUNT(DISTINCT driver) AS drivers_in_violations
FROM all_violations WHERE ts >= {TS_START} AND ts <= {TS_END}
""", "all_violations drivers")
    print("  ", rows)

    print("\n[E] Trip-window vs ts-window: include trips that started before Jan 1")
    rows = run(athena, f"""
WITH first_seen AS (
  SELECT driver, drive_uuid, MIN(ts) AS first_ts, MAX(ts) AS last_ts,
         MAX(TRY_CAST(total_distance AS DOUBLE)) AS dist_km,
         MAX(TRY_CAST(total_time AS BIGINT)) AS dur_sec
  FROM drive_agg
  WHERE drive_uuid IS NOT NULL
  GROUP BY driver, drive_uuid
)
SELECT SUM(dist_km) AS km, SUM(dur_sec) AS sec, COUNT(*) AS trips, COUNT(DISTINCT driver) AS drivers
FROM first_seen
WHERE last_ts >= {TS_START} AND first_ts <= {TS_END}
""", "trip-overlap window")
    print("  ", rows)

    print("\n[F] Top 5 drivers by km in Jan 2026 (per-trip MAX)")
    rows = run(athena, f"""
WITH per_trip AS (
  SELECT driver, drive_uuid,
         MAX(TRY_CAST(total_distance AS DOUBLE)) AS dist_km,
         MAX(TRY_CAST(total_time AS BIGINT)) AS dur_sec
  FROM drive_agg
  WHERE ts >= {TS_START} AND ts <= {TS_END} AND drive_uuid IS NOT NULL
  GROUP BY driver, drive_uuid
)
SELECT driver, SUM(dist_km) AS km, SUM(dur_sec) AS sec, COUNT(*) AS trips
FROM per_trip GROUP BY driver ORDER BY km DESC LIMIT 5
""", "top drivers by km")
    print("  ", rows)

    return 0


if __name__ == "__main__":
    sys.exit(main())
