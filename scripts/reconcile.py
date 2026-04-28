"""Data reconciliation: Excel vs DynamoDB vs Athena side-by-side.

For a given driver / violation type / month, queries DynamoDB (live)
and Athena (S3-backed) with both UTC and Israel timezone boundaries,
then compares against the known Excel value.

Usage:
    .venv\\Scripts\\python scripts\\reconcile.py
    .venv\\Scripts\\python scripts\\reconcile.py --driver 264385 --month 2026-01
    .venv\\Scripts\\python scripts\\reconcile.py --month 2025-12
    .venv\\Scripts\\python scripts\\reconcile.py --all-months
    .venv\\Scripts\\python scripts\\reconcile.py --type over_speeding --month 2026-01

Requires active AWS SSO session.
"""
from __future__ import annotations

import argparse
import calendar
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agentcore-be", "src"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s")
logger = logging.getLogger("reconcile")
logging.getLogger("botocore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("vcomm").setLevel(logging.WARNING)

import boto3
from vcomm.db.dynamodb import query_table

# ---------------------------------------------------------------------------
# Israel timezone helpers
# IST = UTC+2 (winter, roughly last-Sun-Oct .. last-Fri-before-last-Sun-Mar)
# IDT = UTC+3 (summer)
# ---------------------------------------------------------------------------
IST_OFFSET = timedelta(hours=2)
IDT_OFFSET = timedelta(hours=3)
_IST_MONTHS = {10, 11, 12, 1, 2, 3}


def _israel_offset(year: int, month: int) -> timedelta:
    return IST_OFFSET if month in _IST_MONTHS else IDT_OFFSET


def month_boundaries(year: int, month: int) -> dict[str, dict[str, int]]:
    """Epoch-second start/end for a calendar month in UTC and Israel time."""
    last_day = calendar.monthrange(year, month)[1]

    utc_start = int(datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    utc_end = int(datetime(year, month, last_day, 23, 59, 59, tzinfo=timezone.utc).timestamp())

    offset = _israel_offset(year, month)
    isr_tz = timezone(offset)
    isr_start = int(datetime(year, month, 1, 0, 0, 0, tzinfo=isr_tz).timestamp())
    isr_end = int(datetime(year, month, last_day, 23, 59, 59, tzinfo=isr_tz).timestamp())

    return {"utc": {"start": utc_start, "end": utc_end},
            "israel": {"start": isr_start, "end": isr_end}}


def ts_to_str(ts: int, tz_offset: timedelta | None = None) -> str:
    tz = timezone(tz_offset) if tz_offset else timezone.utc
    return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M:%S %Z")


# ---------------------------------------------------------------------------
# DynamoDB helpers (reuses existing cross-account module)
# ---------------------------------------------------------------------------
DDB_TABLE_MAP = {
    "dangerous_approach": "FC_Vehicle_dangerous_app_agg",
    "over_speeding": "FC_Vehicle_over_speeding_agg",
    "harsh_turn": "FC_Harsh_turn_maneuvers_agg",
    "harsh_braking": "FC_Harsh_braking_agg",
    "stop_sign": "FC_Vehicle_stop_sign_agg",
    "red_light": "FC_Vehicle_red_light_agg",
    "curve_speeding": "FC_Vehicle_Curve_speeding_agg",
    "line_passing": "FC_Line_passing_agg",
}

ATHENA_TABLE_MAP = {
    "dangerous_approach": "dangerous_approach_violations",
    "over_speeding": "over_speeding_violations",
    "harsh_turn": "harsh_turn_violations",
    "harsh_braking": "harsh_braking_violations",
    "stop_sign": "stop_sign_violations",
    "red_light": "red_light_violations",
    "curve_speeding": "curve_speeding_violations",
    "line_passing": "line_passing_violations",
}


def ddb_count(driver: str, table: str, start: int, end: int) -> int:
    items = query_table(table, key_field="driver", key_value=driver,
                        sort_key_start=start, sort_key_end=end,
                        projection_fields=["ts"])
    return len(items)


def ddb_boundary_items(driver: str, table: str, start: int, end: int, n: int = 3):
    items = query_table(table, key_field="driver", key_value=driver,
                        sort_key_start=start, sort_key_end=end,
                        projection_fields=["ts", "driver"])
    items.sort(key=lambda x: x.get("ts", 0))
    return items[:n], items[-n:] if len(items) > n else items


def ddb_gap_count(driver: str, table: str, start: int, end: int) -> tuple[int, list[dict]]:
    if start > end:
        return 0, []
    items = query_table(table, key_field="driver", key_value=driver,
                        sort_key_start=start, sort_key_end=end,
                        projection_fields=["ts"])
    return len(items), items


# ---------------------------------------------------------------------------
# Athena helpers (standalone boto3, no import of vcomm.db.athena needed)
# ---------------------------------------------------------------------------
_athena_client = None

ATHENA_REGION = os.environ.get("ATHENA_REGION", "us-east-1")
ATHENA_DATABASE = os.environ.get("ATHENA_DATABASE", "vcomm_analytics")
ATHENA_WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "vcomm-analytics")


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
            raise RuntimeError(f"Athena {state}: {st['QueryExecution']['Status'].get('StateChangeReason','?')}")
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
            rows.append(dict(zip(header, vals)))  # type: ignore[arg-type]
        token = res.get("NextToken")
        if not token:
            break
    return rows


def athena_count(table: str, driver: str, start: int, end: int) -> int:
    sql = f"SELECT COUNT(*) AS cnt FROM {table} WHERE driver='{driver}' AND ts>={start} AND ts<={end}"
    rows = athena_query(sql)
    return int(rows[0]["cnt"]) if rows else 0


def athena_view_count(driver: str, vtype: str, start: int, end: int) -> int:
    sql = (f"SELECT COUNT(*) AS cnt FROM all_violations "
           f"WHERE driver='{driver}' AND violation_type='{vtype}' AND ts>={start} AND ts<={end}")
    rows = athena_query(sql)
    return int(rows[0]["cnt"]) if rows else 0


# ---------------------------------------------------------------------------
# Excel reference data (extracted from PDF reports)
# ---------------------------------------------------------------------------
EXCEL: dict[str, dict[str, dict[str, int]]] = {
    "2026-01": {
        "dangerous_approach": {
            "258865": 30, "259678": 32, "264385": 440, "311589": 11,
            "311650": 10, "322342": 293, "365048": 25, "382960": 18,
            "420080": 15, "510245": 50, "652887": 16, "656789": 17,
            "722239": 143, "726766": 37, "741650": 6, "781583": 315,
            "818179": 5, "823458": 148, "823472": 85, "839820": 64,
        },
        "over_speeding": {
            "258865": 3, "259678": 5, "264385": 56, "311589": 9,
            "311650": 2, "322342": 45, "365048": 15, "382960": 4,
            "420080": 4, "510245": 9, "652887": 6, "656789": 1,
            "722239": 20, "726766": 24, "741650": 7, "781583": 85,
            "818179": 5, "823458": 30, "823472": 16, "839820": 35,
        },
        "harsh_turn": {
            "258865": 6, "259678": 9, "264385": 195, "311589": 43,
            "311650": 3, "322342": 241, "365048": 26, "382960": 21,
            "420080": 12, "510245": 31, "652887": 14, "656789": 15,
            "722239": 37, "726766": 90, "741650": 20, "781583": 251,
            "818179": 15, "823458": 73, "823472": 39, "839820": 210,
        },
    },
    "2025-12": {
        "dangerous_approach": {
            "176603": 8, "248021": 26, "258865": 102, "264385": 373,
            "277005": 15, "304380": 0, "322342": 242, "382960": 16,
            "420010": 25, "420080": 153, "490013": 11, "510245": 38,
            "536981": 11, "652887": 133, "652890": 0, "656789": 30,
            "656815": 0, "722239": 306, "722359": 5, "726766": 19,
            "741410": 0, "741650": 2, "818179": 2, "823458": 149,
            "823472": 96, "826212": 1, "831205": 0, "838227": 10,
            "839820": 224, "839907": 5, "844400": 0, "849137": 0,
            "849372": 6,
        },
        "over_speeding": {
            "176603": 1, "248021": 3, "258865": 14, "264385": 52,
            "277005": 24, "304380": 0, "322342": 41, "382960": 7,
            "420010": 2, "420080": 14, "490013": 2, "510245": 5,
            "536981": 12, "652887": 21, "652890": 0, "656789": 8,
            "656815": 0, "722239": 28, "722359": 4, "726766": 5,
            "741410": 0, "741650": 3, "818179": 1, "823458": 37,
            "823472": 15, "826212": 1, "831205": 0, "838227": 1,
            "839820": 73, "839907": 3, "844400": 0, "849137": 0,
            "849372": 3,
        },
        "harsh_turn": {
            "176603": 2, "248021": 4, "258865": 27, "264385": 246,
            "277005": 33, "304380": 1, "322342": 144, "382960": 19,
            "420010": 6, "420080": 49, "490013": 12, "510245": 12,
            "536981": 74, "652887": 42, "652890": 0, "656789": 21,
            "656815": 0, "722239": 82, "722359": 7, "726766": 10,
            "741410": 0, "741650": 9, "818179": 10, "823458": 82,
            "823472": 51, "826212": 5, "831205": 0, "838227": 14,
            "839820": 462, "839907": 10, "844400": 0, "849137": 0,
            "849372": 7,
        },
    },
    "2025-08": {
        "dangerous_approach": {
            "248021": 30, "258865": 74, "259678": 244, "311906": 81,
            "322342": 321, "490013": 4, "510245": 185, "518522": 10,
            "652888": 46, "652890": 178, "655966": 3, "708609": 0,
            "722239": 305, "781583": 382, "818179": 278, "823458": 648,
            "823472": 234, "827353": 0, "838227": 64, "838249": 23,
            "839820": 111, "839907": 0,
        },
        "over_speeding": {
            "248021": 2, "258865": 22, "259678": 20, "311906": 29,
            "322342": 60, "490013": 1, "510245": 67, "518522": 12,
            "652888": 10, "652890": 34, "655966": 2, "708609": 0,
            "722239": 54, "781583": 124, "818179": 85, "823458": 79,
            "823472": 31, "827353": 0, "838227": 16, "838249": 2,
            "839820": 22, "839907": 1,
        },
        "harsh_turn": {
            "248021": 10, "258865": 26, "259678": 184, "311906": 17,
            "322342": 148, "490013": 1, "510245": 90, "518522": 10,
            "652888": 56, "652890": 112, "655966": 5, "708609": 0,
            "722239": 88, "781583": 219, "818179": 98, "823458": 264,
            "823472": 36, "827353": 2, "838227": 115, "838249": 25,
            "839820": 154, "839907": 5,
        },
    },
}


# ---------------------------------------------------------------------------
# Core reconciliation logic
# ---------------------------------------------------------------------------

def reconcile_one(
    driver: str,
    violation_key: str,
    year: int,
    month: int,
    excel_val: int | None = None,
) -> dict[str, Any]:
    month_key = f"{year}-{month:02d}"
    ddb_tbl = DDB_TABLE_MAP[violation_key]
    ath_tbl = ATHENA_TABLE_MAP[violation_key]
    bounds = month_boundaries(year, month)
    utc, isr = bounds["utc"], bounds["israel"]
    offset = _israel_offset(year, month)

    if excel_val is None:
        excel_val = EXCEL.get(month_key, {}).get(violation_key, {}).get(driver)

    sep = "=" * 72
    print(f"\n{sep}")
    print(f"  driver={driver}  type={violation_key}  month={month_key}")
    print(sep)
    print(f"  DDB table    : {ddb_tbl}")
    print(f"  Athena table : {ath_tbl}")
    print(f"  UTC          : {ts_to_str(utc['start'])} .. {ts_to_str(utc['end'])}")
    print(f"                 epoch {utc['start']} .. {utc['end']}")
    print(f"  Israel       : {ts_to_str(isr['start'], offset)} .. {ts_to_str(isr['end'], offset)}")
    print(f"                 epoch {isr['start']} .. {isr['end']}")
    diff_s = utc["start"] - isr["start"]
    print(f"  Boundary gap : {diff_s}s = {diff_s/3600:.1f}h  (Israel start is earlier in epoch)")
    print()

    # 1. Excel
    print(f"  [EXCEL]                  {excel_val if excel_val is not None else 'N/A'}")

    # 2. DynamoDB UTC
    print(f"  Querying DDB (UTC)...", end="", flush=True)
    d_utc = ddb_count(driver, ddb_tbl, utc["start"], utc["end"])
    print(f"   {d_utc}")

    # 3. DynamoDB Israel
    print(f"  Querying DDB (Israel)...", end="", flush=True)
    d_isr = ddb_count(driver, ddb_tbl, isr["start"], isr["end"])
    print(f"   {d_isr}")

    # 4. Athena direct table UTC
    print(f"  Querying Athena table (UTC)...", end="", flush=True)
    a_utc = athena_count(ath_tbl, driver, utc["start"], utc["end"])
    print(f"   {a_utc}")

    # 5. Athena direct table Israel
    print(f"  Querying Athena table (Israel)...", end="", flush=True)
    a_isr = athena_count(ath_tbl, driver, isr["start"], isr["end"])
    print(f"   {a_isr}")

    # 6. Athena view UTC
    print(f"  Querying Athena view (UTC)...", end="", flush=True)
    v_utc = athena_view_count(driver, ath_tbl, utc["start"], utc["end"])
    print(f"   {v_utc}")

    # 7. Athena view Israel
    print(f"  Querying Athena view (Israel)...", end="", flush=True)
    v_isr = athena_view_count(driver, ath_tbl, isr["start"], isr["end"])
    print(f"   {v_isr}")

    # Summary table
    sources = [
        ("Excel", excel_val),
        ("DynamoDB (UTC)", d_utc),
        ("DynamoDB (Israel)", d_isr),
        ("Athena table (UTC)", a_utc),
        ("Athena table (Israel)", a_isr),
        ("Athena view (UTC)", v_utc),
        ("Athena view (Israel)", v_isr),
    ]
    print(f"\n  {'Source':<28} {'Count':>7}  {'vs Excel':>10}")
    print(f"  {'-'*28} {'-'*7}  {'-'*10}")
    for name, val in sources:
        if val is not None and excel_val is not None:
            d = val - excel_val
            ds = f"{d:+d}" if d != 0 else "MATCH"
        else:
            ds = "N/A"
        print(f"  {name:<28} {str(val) if val is not None else 'N/A':>7}  {ds:>10}")

    # Boundary events
    print(f"\n  --- Boundary events (DDB, UTC window) ---")
    first, last = ddb_boundary_items(driver, ddb_tbl, utc["start"], utc["end"], 3)
    for label, evts in [("FIRST 3", first), ("LAST 3", last)]:
        print(f"  {label}:")
        for e in evts:
            t = e.get("ts", 0)
            print(f"    ts={t}  UTC={ts_to_str(t)}  Israel={ts_to_str(t, offset)}")

    # Gap analysis: events in the timezone boundary gap
    if isr["start"] < utc["start"]:
        gap_cnt, gap_items = ddb_gap_count(driver, ddb_tbl, isr["start"], utc["start"] - 1)
        print(f"\n  --- Start-of-month gap (Israel includes, UTC excludes) ---")
        print(f"  Range: epoch {isr['start']}..{utc['start']-1}  ({ts_to_str(isr['start'])}..{ts_to_str(utc['start']-1)})")
        print(f"  Events in gap: {gap_cnt}")
        for e in gap_items[:5]:
            t = e.get("ts", 0)
            print(f"    ts={t}  UTC={ts_to_str(t)}  Israel={ts_to_str(t, offset)}")

    if utc["end"] > isr["end"]:
        gap_cnt, gap_items = ddb_gap_count(driver, ddb_tbl, isr["end"] + 1, utc["end"])
        print(f"\n  --- End-of-month gap (UTC includes, Israel excludes) ---")
        print(f"  Range: epoch {isr['end']+1}..{utc['end']}  ({ts_to_str(isr['end']+1)}..{ts_to_str(utc['end'])})")
        print(f"  Events in gap: {gap_cnt}")
        for e in gap_items[:5]:
            t = e.get("ts", 0)
            print(f"    ts={t}  UTC={ts_to_str(t)}  Israel={ts_to_str(t, offset)}")

    # Match detection
    print(f"\n  --- Match analysis ---")
    if excel_val is not None:
        matches = [n for n, v in sources[1:] if v == excel_val]
        if matches:
            print(f"  EXACT MATCH: {', '.join(matches)} == Excel ({excel_val})")
        else:
            closest = min(sources[1:], key=lambda x: abs((x[1] or 0) - excel_val))
            print(f"  No exact match. Closest: {closest[0]} = {closest[1]} (delta {(closest[1] or 0) - excel_val:+d})")
    print()

    return {
        "driver": driver, "type": violation_key, "month": month_key,
        "excel": excel_val,
        "ddb_utc": d_utc, "ddb_isr": d_isr,
        "ath_utc": a_utc, "ath_isr": a_isr,
        "view_utc": v_utc, "view_isr": v_isr,
    }


def print_summary(results: list[dict]):
    print(f"\n{'='*100}")
    print(f"  RECONCILIATION SUMMARY  ({len(results)} cases)")
    print(f"{'='*100}")
    hdr = f"  {'Driver':<10} {'Type':<22} {'Month':<8} {'Excel':>6} {'DDB_UTC':>8} {'DDB_ISR':>8} {'ATH_UTC':>8} {'ATH_ISR':>8} {'Best Match':<20}"
    print(hdr)
    print(f"  {'-'*10} {'-'*22} {'-'*8} {'-'*6} {'-'*8} {'-'*8} {'-'*8} {'-'*8} {'-'*20}")

    for r in results:
        ex = r["excel"]
        best = "N/A"
        if ex is not None:
            cands = [("DDB_UTC", r["ddb_utc"]), ("DDB_ISR", r["ddb_isr"]),
                     ("ATH_UTC", r["ath_utc"]), ("ATH_ISR", r["ath_isr"])]
            exact = [n for n, v in cands if v == ex]
            if exact:
                best = ", ".join(exact)
            else:
                c = min(cands, key=lambda x: abs(x[1] - ex))
                best = f"~{c[0]}({c[1]-ex:+d})"
        print(f"  {r['driver']:<10} {r['type']:<22} {r['month']:<8} "
              f"{str(ex) if ex is not None else 'N/A':>6} "
              f"{r['ddb_utc']:>8} {r['ddb_isr']:>8} "
              f"{r['ath_utc']:>8} {r['ath_isr']:>8} {best:<20}")

    # Pattern analysis
    total = len([r for r in results if r["excel"] is not None])
    if total == 0:
        return

    utc_match = sum(1 for r in results if r["excel"] is not None and r["ddb_utc"] == r["excel"])
    isr_match = sum(1 for r in results if r["excel"] is not None and r["ddb_isr"] == r["excel"])
    ath_ddb = sum(1 for r in results if r["ddb_utc"] == r["ath_utc"])
    view_tbl = sum(1 for r in results if r["ath_utc"] == r["view_utc"])

    # Check for consistent offset
    utc_deltas = [r["ddb_utc"] - r["excel"] for r in results if r["excel"] is not None and r["excel"] > 0]
    isr_deltas = [r["ddb_isr"] - r["excel"] for r in results if r["excel"] is not None and r["excel"] > 0]

    print(f"\n  --- Pattern analysis ---")
    print(f"  DDB(UTC)==Excel   : {utc_match}/{total}")
    print(f"  DDB(Israel)==Excel: {isr_match}/{total}")
    print(f"  Athena==DynamoDB  : {ath_ddb}/{len(results)}")
    print(f"  View==Table       : {view_tbl}/{len(results)}")

    if isr_match > utc_match:
        print(f"  ==> Excel likely uses ISRAEL timezone boundaries")
    elif utc_match > isr_match:
        print(f"  ==> Excel likely uses UTC timezone boundaries")
    elif utc_match == 0 and isr_match == 0:
        print(f"  ==> Neither UTC nor Israel matches — likely different aggregation logic")

    if ath_ddb == len(results):
        print(f"  ==> Athena and DynamoDB are CONSISTENT (same data)")
    else:
        diff_cases = [(r["driver"], r["month"], r["ddb_utc"], r["ath_utc"])
                      for r in results if r["ddb_utc"] != r["ath_utc"]]
        print(f"  ==> Athena/DynamoDB DIFFER in {len(diff_cases)} case(s):")
        for drv, mo, dv, av in diff_cases[:5]:
            print(f"      driver={drv} month={mo} DDB={dv} ATH={av} delta={av-dv:+d}")

    if utc_deltas:
        print(f"\n  DDB(UTC)-Excel deltas: min={min(utc_deltas):+d} max={max(utc_deltas):+d} "
              f"avg={sum(utc_deltas)/len(utc_deltas):+.1f}")
    if isr_deltas:
        print(f"  DDB(ISR)-Excel deltas: min={min(isr_deltas):+d} max={max(isr_deltas):+d} "
              f"avg={sum(isr_deltas)/len(isr_deltas):+.1f}")


def main():
    parser = argparse.ArgumentParser(description="VCOMM data reconciliation")
    parser.add_argument("--month", default="2026-01", help="YYYY-MM (default: 2026-01)")
    parser.add_argument("--driver", default=None, help="Single driver ID")
    parser.add_argument("--type", default="dangerous_approach", dest="vtype", help="Violation type key")
    parser.add_argument("--top", type=int, default=5, help="Top N drivers from Excel to check")
    parser.add_argument("--all-months", action="store_true", help="Run for all months in Excel data")
    args = parser.parse_args()

    results: list[dict] = []

    if args.driver:
        y, m = map(int, args.month.split("-"))
        results.append(reconcile_one(args.driver, args.vtype, y, m))

    elif args.all_months:
        for mk in sorted(EXCEL.keys()):
            y, m = map(int, mk.split("-"))
            for vt, drivers in EXCEL[mk].items():
                top = sorted(drivers.items(), key=lambda x: -x[1])[:args.top]
                for did, ev in top:
                    if ev == 0:
                        continue
                    results.append(reconcile_one(did, vt, y, m, ev))
    else:
        y, m = map(int, args.month.split("-"))
        excel_month = EXCEL.get(args.month, {}).get(args.vtype, {})
        top = sorted(excel_month.items(), key=lambda x: -x[1])[:args.top]
        if not top:
            print(f"No Excel data for {args.month} / {args.vtype}")
            sys.exit(1)
        for did, ev in top:
            results.append(reconcile_one(did, args.vtype, y, m, ev))

    if len(results) > 1:
        print_summary(results)


if __name__ == "__main__":
    main()
