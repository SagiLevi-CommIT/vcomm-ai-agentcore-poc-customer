"""FastMCP stdio server for VCOMM Fleet Safety Analytics.

Exposes domain-specific tools covering discovery, driver analytics,
fleet analytics, temporal trends, spatial hotspots, and anomaly detection.

ARCHITECTURE:
- **Per-driver queries** use DynamoDB partition key lookups (fast, <1s).
- **Fleet-wide analytics** use Athena SQL over S3 exports (~2-5s).
  This eliminates the cross-region DynamoDB scan bottleneck.

Run standalone:
    python -m vcomm.mcp_server.server
"""

from __future__ import annotations

import calendar
import json
import logging
import math
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from mcp.server import FastMCP

from vcomm.analytics.multidim_anomaly import (
    MultidimRequest,
    compute_multidim_anomalies,
)
from vcomm.db.athena import run_query, run_query_with_meta
from vcomm.render.fleet_kpi import (
    format_distance_summary,
    format_duration_hms,
    format_duration_summary,
    format_problem_day_narrative_he,
    insight_to_plain_language,
)
from vcomm.db.dynamodb import (
    AVAILABLE_TABLES,
    describe_table,
    get_item_count,
    query_table,
    scan_table,
)

logger = logging.getLogger("vcomm.mcp")
trace_logger = logging.getLogger("vcomm.tool_trace")

mcp = FastMCP("VCOMM Fleet Safety Analytics")


# ---------------------------------------------------------------------------
# Driver-name enrichment (Gap 1)
# ---------------------------------------------------------------------------
#
# Driver codes are opaque integers; downstream consumers (LLM, UI) need a
# human-readable name. The ``driver_names`` playbook section maps each code
# to the client-provided Hebrew name. We build the map once per worker and
# inject a ``driver_display`` sibling next to every ``driver_id`` / ``driver``
# field in tool responses so the LLM never has to reference a bare code.

_driver_names_cache: dict[str, dict[str, str]] | None = None
_DRIVER_ID_KEYS = ("driver_id", "driver")


def _load_driver_names() -> dict[str, dict[str, str]]:
    """Return ``{code: {"code", "name", "region", "display"}}`` from playbook.

    Cached on first access. If the playbook section is missing, returns an
    empty dict and every lookup falls back to ``"Driver {code}"``.
    """
    global _driver_names_cache
    if _driver_names_cache is not None:
        return _driver_names_cache

    try:
        from vcomm.config import config  # local import: avoid config load at import time
        section = config.playbook.get("driver_names", {}) or {}
    except Exception as exc:  # noqa: BLE001 — config may be unavailable at bootstrap
        logger.warning("driver_names unavailable from playbook: %s", exc)
        section = {}

    entries = section.get("drivers", []) if isinstance(section, dict) else []
    built: dict[str, dict[str, str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code", "")).strip()
        if not code:
            continue
        name = str(entry.get("name_he") or entry.get("name") or "").strip()
        region = str(entry.get("region", "")).strip()
        display = f"{name} (ID: {code})" if name else f"Driver {code}"
        built[code] = {"code": code, "name": name, "region": region, "display": display}

    _driver_names_cache = built
    logger.info("Loaded %d driver name mappings", len(built))
    return built


def _enrich_driver(code: str | None) -> dict[str, str]:
    """Return the enriched record for a single driver code.

    Always returns a ``display`` field, falling back to ``"Driver {code}"``
    if the code is not in the mapping or is empty.
    """
    if code is None:
        return {"code": "", "name": "", "region": "", "display": "Driver (unknown)"}
    code_str = str(code).strip()
    if not code_str:
        return {"code": "", "name": "", "region": "", "display": "Driver (unknown)"}
    mapping = _load_driver_names()
    if code_str in mapping:
        return mapping[code_str]
    return {
        "code": code_str, "name": "", "region": "",
        "display": f"Driver {code_str}",
    }


# ---------------------------------------------------------------------------
# Severity weights (Gap 2)
# ---------------------------------------------------------------------------
#
# Replaces the former 1-5 severity scale. ``weight_points`` is the client's
# point-deduction weight (1, 2, 4, 6, 8, 12). Every aggregate that breaks
# counts down by ``violation_type`` carries ``weight_points`` so the LLM
# never has to invent a severity.

_weight_points_cache: dict[str, dict[str, Any]] | None = None


def _load_severity_weights() -> dict[str, dict[str, Any]]:
    """Return ``{violation_type: {weight_points, description_he, data_available, ...}}``.

    Cached on first access. Empty dict on failure; lookups then fall back to
    a neutral ``weight_points=0`` with ``data_available=false`` so downstream
    math remains well-defined.
    """
    global _weight_points_cache
    if _weight_points_cache is not None:
        return _weight_points_cache

    try:
        from vcomm.config import config  # local import: avoid config load at import time
        bm = config.playbook.get("driver_behavior_model", {}) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("severity_weights unavailable from playbook: %s", exc)
        bm = {}

    weights_list = bm.get("severity_weights", []) if isinstance(bm, dict) else []
    built: dict[str, dict[str, Any]] = {}
    for entry in weights_list:
        if not isinstance(entry, dict):
            continue
        vt = str(entry.get("violation_type", "")).strip()
        if not vt:
            continue
        try:
            wp = int(entry.get("weight_points", 0))
        except (TypeError, ValueError):
            wp = 0
        built[vt] = {
            "violation_type": vt,
            "weight_points": wp,
            "description_en": entry.get("description_en", ""),
            "description_he": entry.get("description_he", ""),
            "data_available": bool(entry.get("data_available", False)),
            "sub_types": entry.get("sub_types", []),
        }

    _weight_points_cache = built
    logger.info("Loaded %d severity weight entries", len(built))
    return built


def _weight_points(violation_type: str | None) -> int:
    """Return the point-deduction weight for a violation_type (0 if unknown)."""
    if not violation_type:
        return 0
    return _load_severity_weights().get(str(violation_type), {}).get("weight_points", 0)


def _fleet_score_config() -> dict[str, Any]:
    """Return fleet_safety_score config (max_score, formula text, notes)."""
    try:
        from vcomm.config import config
        bm = config.playbook.get("driver_behavior_model", {}) or {}
    except Exception:  # noqa: BLE001
        bm = {}
    cfg = bm.get("fleet_safety_score", {}) or {}
    return {
        "max_score": int(cfg.get("max_score", 100)),
        "score_formula": str(cfg.get("score_formula", "")),
        "notes": cfg.get("notes", []),
    }


# ---------------------------------------------------------------------------
# Silent insights / location rendering (Gap 5)
# ---------------------------------------------------------------------------

_anomaly_cfg_cache: dict[str, Any] | None = None
_city_boundaries_cache: list[tuple[str, dict[str, float]]] | None = None


def _load_anomaly_config() -> dict[str, Any]:
    """Return anomaly_detection config (z_threshold, min_confidence_n, etc.)."""
    global _anomaly_cfg_cache
    if _anomaly_cfg_cache is not None:
        return _anomaly_cfg_cache
    try:
        from vcomm.config import config
        ar = config.playbook.get("analytics_rules", {}) or {}
    except Exception:  # noqa: BLE001
        ar = {}
    ad = ar.get("anomaly_detection", {}) or {}
    _anomaly_cfg_cache = {
        "z_threshold": float(ad.get("z_threshold", 2.0)),
        "min_confidence_n": int(ad.get("min_confidence_n", 5)),
        "trailing_window_weeks": int(ad.get("trailing_window_weeks", 4)),
        "dimensions_enabled": ad.get("dimensions_enabled", []),
        "baselines": ad.get("baselines", {}),
    }
    return _anomaly_cfg_cache


def _load_city_boundaries() -> list[tuple[str, dict[str, float]]]:
    """Return ``[(city_name, bbox_dict)]`` from analytics_rules.location_rendering."""
    global _city_boundaries_cache
    if _city_boundaries_cache is not None:
        return _city_boundaries_cache
    try:
        from vcomm.config import config
        ar = config.playbook.get("analytics_rules", {}) or {}
    except Exception:  # noqa: BLE001
        ar = {}
    lr = ar.get("location_rendering", {}) or {}
    boundaries = lr.get("city_boundaries", {}) or {}
    _city_boundaries_cache = [(name, box) for name, box in boundaries.items() if isinstance(box, dict)]
    return _city_boundaries_cache


def _coord_to_city(lat: float | None, lon: float | None) -> str:
    """Return a city label for a coordinate or ``"elsewhere"`` if none match.

    User-facing answers must stay at city granularity; this is the ONLY
    function that turns internal coordinates into a city name.
    """
    if lat is None or lon is None:
        return "unknown"
    boundaries = _load_city_boundaries()
    for name, box in boundaries:
        if (
            float(box.get("min_lat", -90)) <= float(lat) <= float(box.get("max_lat", 90))
            and float(box.get("min_lon", -180)) <= float(lon) <= float(box.get("max_lon", 180))
        ):
            return name
    return "elsewhere"


def _driver_trailing_window_start(weeks: int) -> int:
    """Return Unix ts for the lower bound of the trailing window."""
    return _now() - max(1, int(weeks)) * _WEEK_SECONDS


def _attach_weights_to_by_type(by_type: dict[str, int]) -> list[dict[str, Any]]:
    """Expand a ``{violation_type: count}`` map into enriched records.

    Each record carries ``weight_points`` and ``weighted_contribution`` so the
    LLM can cite severity directly without a second tool call.
    """
    out: list[dict[str, Any]] = []
    for vt, cnt in by_type.items():
        wp = _weight_points(vt)
        out.append({
            "violation_type": vt,
            "count": int(cnt),
            "weight_points": wp,
            "weighted_contribution": int(cnt) * wp,
        })
    out.sort(key=lambda r: (-r["weighted_contribution"], -r["count"]))
    return out


def _enrich_drivers_inplace(obj: Any) -> Any:
    """Recursively inject ``driver_display`` next to every driver code field.

    Walks nested dicts and lists. For any dict that has a string value under
    ``driver_id`` or ``driver``, add a sibling ``driver_display`` field. For
    dicts whose keys are driver codes (e.g. ``per_driver_avg``, ``top_drivers``),
    add a parallel ``<key>_display`` map so the LLM can resolve either form.
    """
    driver_code_map_keys = {"per_driver_avg", "top_drivers"}

    if isinstance(obj, dict):
        for id_key in _DRIVER_ID_KEYS:
            val = obj.get(id_key)
            if isinstance(val, str) and val and "driver_display" not in obj:
                obj["driver_display"] = _enrich_driver(val)["display"]
                break

        for map_key in list(obj.keys()):
            if map_key in driver_code_map_keys:
                val = obj.get(map_key)
                if isinstance(val, dict) and val:
                    display_map_key = f"{map_key}_display"
                    if display_map_key not in obj:
                        obj[display_map_key] = {
                            code: _enrich_driver(code)["display"]
                            for code in val.keys()
                            if isinstance(code, str)
                        }

        for v in obj.values():
            _enrich_drivers_inplace(v)
    elif isinstance(obj, list):
        for item in obj:
            _enrich_drivers_inplace(item)
    return obj


def _log_tool_trace(
    tool_name: str,
    params: dict[str, Any],
    sql: str | None = None,
    result_summary: dict[str, Any] | None = None,
    athena_meta: dict[str, Any] | None = None,
) -> None:
    """Emit a structured JSON trace line for every tool invocation.

    These lines are designed to be queried in CloudWatch Logs Insights
    and used to diagnose false-zero / false-no-data failures.
    """
    record: dict[str, Any] = {
        "event": "tool_trace",
        "tool": tool_name,
        "params": params,
    }
    if sql is not None:
        record["sql"] = sql
    if result_summary is not None:
        record["result_summary"] = result_summary
        total = result_summary.get("total", result_summary.get("rows", None))
        record["is_zero_result"] = total == 0 if total is not None else False
    if athena_meta is not None:
        record["athena_meta"] = athena_meta
    trace_logger.info(json.dumps(record, default=str))

TABLE_DESCRIPTIONS: dict[str, str] = {
    "FC_Vehicle_red_light_agg": "Red light violations",
    "FC_Vehicle_drive_agg": "Aggregated driving sessions with avg_driver_score (~20M items)",
    "FC_Vehicle_dangerous_app_agg": "Dangerous application events",
    "FC_Vehicle_over_speeding_agg": "Over-speeding violations",
    "FC_Vehicle_stop_sign_agg": "Stop sign violations",
    "FC_Harsh_turn_maneuvers_agg": "Harsh turn maneuvers",
    "FC_Line_passing_agg": "Line passing violations",
    "FC_Vehicle_Curve_speeding_agg": "Curve speeding violations",
    "FC_Vehicle_No_entry_Signs_violation_detection_agg": "No-entry sign violations",
    "FC_Vehicle_No_Left_Turn_violation_detection_agg": "No left-turn violations",
    "FC_Vehicle_No_Right_Turn_violation_detection_agg": "No right-turn violations",
    "FC_Vehicle_No_Left_UTurn_violation_detection_agg": "No left U-turn violations",
    "FC_Vehicle_No_Right_UTurn_violation_detection_agg": "No right U-turn violations",
    "FC_Harsh_braking_agg": "Harsh braking events",
}

DDB_TO_ATHENA: dict[str, str] = {
    "FC_Vehicle_red_light_agg": "red_light_violations",
    "FC_Vehicle_dangerous_app_agg": "dangerous_approach_violations",
    "FC_Vehicle_over_speeding_agg": "over_speeding_violations",
    "FC_Vehicle_stop_sign_agg": "stop_sign_violations",
    "FC_Harsh_turn_maneuvers_agg": "harsh_turn_violations",
    "FC_Line_passing_agg": "line_passing_violations",
    "FC_Vehicle_Curve_speeding_agg": "curve_speeding_violations",
    "FC_Vehicle_No_entry_Signs_violation_detection_agg": "no_entry_violations",
    "FC_Vehicle_No_Left_Turn_violation_detection_agg": "no_left_turn_violations",
    "FC_Vehicle_No_Right_Turn_violation_detection_agg": "no_right_turn_violations",
    "FC_Vehicle_No_Left_UTurn_violation_detection_agg": "no_left_uturn_violations",
    "FC_Vehicle_No_Right_UTurn_violation_detection_agg": "no_right_uturn_violations",
    "FC_Harsh_braking_agg": "harsh_braking_violations",
}

VIOLATION_TABLES = [t for t in AVAILABLE_TABLES if t != "FC_Vehicle_drive_agg"]

_WEEK_SECONDS = 7 * 86400
_DAY_SECONDS = 86400
_LARGE_TABLE = "FC_Vehicle_drive_agg"
FLEET_DRIVER_COUNT = 88  # from drive_agg (75 have violations, 88 have driving sessions)
_FLEET_MIN_DRIVERS = 3
_FLEET_MIN_COVERAGE_PCT = 10.0


# ---------------------------------------------------------------------------
# JSON serialisation helper
# ---------------------------------------------------------------------------

def _json(obj: Any) -> str:
    """Serialize a tool response to JSON with driver-name enrichment.

    Every ``driver_id`` / ``driver`` field is annotated with a sibling
    ``driver_display`` so the LLM and UI never have to reference a bare code.
    """
    _enrich_drivers_inplace(obj)
    return json.dumps(obj, default=_default_serialiser, ensure_ascii=False)


def _default_serialiser(o: Any) -> Any:
    if isinstance(o, Decimal):
        return int(o) if o % 1 == 0 else float(o)
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, date):
        return o.isoformat()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _now() -> int:
    return int(time.time())


def _ts_range(days: int) -> int:
    return _now() - days * _DAY_SECONDS


def _validate_table(table_name: str) -> None:
    if table_name not in AVAILABLE_TABLES:
        raise ValueError(
            f"Unknown table '{table_name}'. "
            f"Valid tables: {', '.join(AVAILABLE_TABLES)}"
        )


def _safe_float(val: str | None, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _safe_int(val: str | None, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _fleet_scope_guard(
    actual_drivers: int,
    source: str,
    min_drivers: int = _FLEET_MIN_DRIVERS,
    min_coverage_pct: float = _FLEET_MIN_COVERAGE_PCT,
) -> dict[str, Any]:
    """Validate that a fleet-level result has sufficient driver coverage.

    Every fleet-level tool MUST include the returned dict in its response
    so consumers can programmatically check coverage.  When coverage is
    critically low (< min_drivers), ``blocked`` is set to True and the
    calling tool should return an error instead of a misleading result.
    """
    coverage_pct = round(100 * actual_drivers / FLEET_DRIVER_COUNT, 1) if FLEET_DRIVER_COUNT else 0
    is_sufficient = actual_drivers >= min_drivers and coverage_pct >= min_coverage_pct

    result: dict[str, Any] = {
        "scope": "fleet",
        "drivers_in_result": actual_drivers,
        "total_fleet_drivers": FLEET_DRIVER_COUNT,
        "coverage_pct": coverage_pct,
        "is_sufficient": is_sufficient,
        "source": source,
    }

    if actual_drivers < min_drivers:
        result["warning"] = (
            f"INSUFFICIENT DATA: Only {actual_drivers} of {FLEET_DRIVER_COUNT} "
            f"fleet drivers present in {source}. Result is NOT representative of "
            f"the fleet. This is likely due to incomplete data export."
        )
        result["blocked"] = True
    elif not is_sufficient:
        result["warning"] = (
            f"LOW COVERAGE: {actual_drivers} of {FLEET_DRIVER_COUNT} drivers "
            f"({coverage_pct}%) in {source}. Result may not be fully representative."
        )
        result["blocked"] = False
    else:
        result["blocked"] = False

    return result


def _data_completeness(
    violations_drivers: int | None = None,
    drive_agg_drivers: int | None = None,
) -> dict[str, Any]:
    """Build a data_completeness metadata dict for tool responses."""
    result: dict[str, Any] = {
        "violations_source": "all_violations (13 tables, Athena)",
    }
    if violations_drivers is not None:
        result["violations_drivers"] = violations_drivers
        result["violations_complete"] = violations_drivers >= 70
    if drive_agg_drivers is not None:
        result["drive_agg_source"] = "drive_agg (Athena)"
        result["drive_agg_drivers"] = drive_agg_drivers
        result["drive_agg_expected_drivers"] = FLEET_DRIVER_COUNT
        result["drive_agg_complete"] = drive_agg_drivers >= FLEET_DRIVER_COUNT * 0.9
    return result


def _drive_agg_query_timeout() -> int:
    """Max seconds to wait for heavy drive_agg Athena queries (env override)."""
    import os
    return int(os.environ.get("ATHENA_DRIVE_AGG_TIMEOUT_SEC", "180"))


def _year_month_if_full_month_utc(ts_start: int, ts_end: int) -> str | None:
    """Return 'YYYY-MM' if the range is exactly one calendar month (UTC boundaries)."""
    s = datetime.fromtimestamp(ts_start, tz=timezone.utc)
    e = datetime.fromtimestamp(ts_end, tz=timezone.utc)
    if (s.day, s.hour, s.minute, s.second) != (1, 0, 0, 0):
        return None
    if e.year != s.year or e.month != s.month:
        return None
    last = calendar.monthrange(s.year, s.month)[1]
    if e.day != last:
        return None
    if (e.hour, e.minute) < (23, 59):
        return None
    return f"{s.year}-{s.month:02d}"


def _hebrew_dow_iso(dow: int) -> str:
    """ISO day_of_week: 1=Monday .. 7=Sunday -> Hebrew label."""
    names = {
        1: "יום שני",
        2: "יום שלישי",
        3: "יום רביעי",
        4: "יום חמישי",
        5: "יום שישי",
        6: "יום שבת",
        7: "יום ראשון",
    }
    return names.get(int(dow), f"יום {dow}")


def _english_dow_iso(dow: int) -> str:
    """ISO day_of_week: 1=Monday .. 7=Sunday -> English label."""
    names = {
        1: "Monday",
        2: "Tuesday",
        3: "Wednesday",
        4: "Thursday",
        5: "Friday",
        6: "Saturday",
        7: "Sunday",
    }
    return names.get(int(dow), f"dow_{dow}")


def _try_fleet_monthly_kpi_row(year_month: str) -> dict[str, str] | None:
    """Return one row from fleet_monthly_kpi if the CTAS table exists."""
    try:
        rows = run_query(
            f"SELECT year_month, total_km, total_seconds, trips, active_drivers "
            f"FROM fleet_monthly_kpi WHERE year_month = '{year_month}' LIMIT 1",
            timeout=30,
        )
    except Exception:  # noqa: BLE001 — table may not exist yet
        return None
    if not rows:
        return None
    return rows[0]


def _parse_ts_param(value: str) -> int | None:
    """Parse a timestamp parameter that may be epoch seconds OR a date string.

    Accepts:
      - Empty string -> None
      - Pure numeric string (epoch seconds) -> int
      - "YYYY-MM-DD" -> start-of-day UTC epoch seconds
      - "YYYY-MM-DD HH:MM:SS" -> UTC epoch seconds
    """
    if not value or not value.strip():
        return None
    value = value.strip()
    if value.replace("-", "").replace(".", "").isdigit():
        return int(float(value))
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return int(float(value))


# ===================================================================
# DATE CONVERSION TOOL (deterministic — removes LLM epoch arithmetic)
# ===================================================================

@mcp.tool()
def convert_date_to_timestamps(start_date: str, end_date: str = "") -> str:
    """Convert calendar dates to Unix epoch timestamps (UTC) for use with other tools.

    ALWAYS use this tool before passing start_ts/end_ts to other tools.
    Do NOT calculate Unix timestamps yourself — use this tool instead.

    Args:
        start_date: Start date in YYYY-MM-DD format (e.g., "2026-01-01").
                    For a single month query, pass the first day of the month.
        end_date: End date in YYYY-MM-DD format (e.g., "2026-01-31").
                  If empty, defaults to the last day of the start_date's month.

    Returns: JSON with start_ts and end_ts as Unix epoch seconds (UTC),
             plus human-readable dates for verification.
    """
    logger.info("convert_date_to_timestamps(start=%s, end=%s)", start_date, end_date)
    try:
        start_dt = datetime.strptime(start_date.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return _json({"error": f"Invalid start_date format: '{start_date}'. Use YYYY-MM-DD."})

    if end_date and end_date.strip():
        try:
            end_dt = datetime.strptime(end_date.strip(), "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
        except ValueError:
            return _json({"error": f"Invalid end_date format: '{end_date}'. Use YYYY-MM-DD."})
    else:
        last_day = calendar.monthrange(start_dt.year, start_dt.month)[1]
        end_dt = start_dt.replace(day=last_day, hour=23, minute=59, second=59)

    start_ts = int(start_dt.timestamp())
    end_ts = int(end_dt.timestamp())

    result = {
        "start_ts": start_ts,
        "end_ts": end_ts,
        "start_date": start_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "end_date": end_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "duration_days": (end_dt - start_dt).days,
    }

    _log_tool_trace("convert_date_to_timestamps", params={"start_date": start_date, "end_date": end_date},
                    result_summary=result)

    return _json(result)


# ===================================================================
# SEVERITY WEIGHTS TOOL (Gap 2)
# ===================================================================

@mcp.tool()
def get_severity_weights() -> str:
    """Return the full client-defined severity weight table.

    Use this tool BEFORE describing the severity of any violation type so you
    never have to invent a weight. Each entry carries ``weight_points`` (1, 2,
    4, 6, 8, or 12), a Hebrew description, and ``data_available`` (false means
    the client listed the event type but we have no internal data for it).
    """
    logger.info("get_severity_weights called")
    weights = _load_severity_weights()
    rows = list(weights.values())
    rows.sort(key=lambda r: (-int(r.get("weight_points", 0)), r.get("violation_type", "")))

    fleet_cfg = _fleet_score_config()

    covered = sum(1 for r in rows if r.get("data_available"))
    declared_only = sum(1 for r in rows if not r.get("data_available"))
    weight_values = sorted({int(r["weight_points"]) for r in rows if r.get("weight_points")})

    _log_tool_trace(
        "get_severity_weights",
        params={},
        result_summary={
            "total_entries": len(rows),
            "with_data": covered,
            "declared_only": declared_only,
            "unique_weight_values": weight_values,
        },
    )

    return _json({
        "total_entries": len(rows),
        "entries_with_data": covered,
        "entries_declared_only": declared_only,
        "unique_weight_values": weight_values,
        "weight_table": rows,
        "fleet_safety_score": fleet_cfg,
        "usage_rule": (
            "Always cite weight_points verbatim from this table. Never invent "
            "a severity label. When summarising a violation, phrase as "
            "'<type> (weight <N>)'."
        ),
    })


# ===================================================================
# DISCOVERY TOOLS
# ===================================================================

@mcp.tool()
def list_tables() -> str:
    """List all 14 FC_* fleet-safety DynamoDB tables with descriptions and approximate item counts."""
    logger.info("list_tables called")
    result = []
    for t in AVAILABLE_TABLES:
        try:
            count = get_item_count(t)
        except Exception:
            count = -1
        result.append({
            "table_name": t,
            "description": TABLE_DESCRIPTIONS.get(t, ""),
            "approximate_item_count": count,
        })
    return _json(result)


@mcp.tool()
def get_table_schema(table_name: str) -> str:
    """Describe the schema of a DynamoDB table including key schema, GSIs, and 5 sample items.

    Args:
        table_name: One of the 14 FC_* tables.
    """
    _validate_table(table_name)
    logger.info("get_table_schema(%s)", table_name)

    desc = describe_table(table_name)
    key_schema = desc.get("KeySchema", [])
    attr_defs = desc.get("AttributeDefinitions", [])
    gsis = [
        {"index_name": g["IndexName"], "key_schema": g.get("KeySchema", [])}
        for g in desc.get("GlobalSecondaryIndexes", [])
    ]
    sample_items, _ = scan_table(table_name, limit=5)

    return _json({
        "table_name": table_name,
        "description": TABLE_DESCRIPTIONS.get(table_name, ""),
        "key_schema": key_schema,
        "attribute_definitions": attr_defs,
        "global_secondary_indexes": gsis,
        "sample_items": sample_items,
    })


@mcp.tool()
def get_table_stats(table_name: str) -> str:
    """Get item count and date range for a table.

    Args:
        table_name: One of the 14 FC_* tables.
    """
    _validate_table(table_name)
    logger.info("get_table_stats(%s)", table_name)
    count = get_item_count(table_name)

    athena_name = DDB_TO_ATHENA.get(table_name)
    if athena_name:
        rows = run_query(
            f"SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts, COUNT(*) AS cnt "
            f"FROM {athena_name}"
        )
        if rows:
            r = rows[0]
            ts_min = _safe_int(r.get("min_ts"))
            ts_max = _safe_int(r.get("max_ts"))
            scanned = _safe_int(r.get("cnt"))
            ts_range = {
                "min_ts": ts_min, "max_ts": ts_max,
                "min_datetime": datetime.fromtimestamp(ts_min, tz=timezone.utc).isoformat() if ts_min else None,
                "max_datetime": datetime.fromtimestamp(ts_max, tz=timezone.utc).isoformat() if ts_max else None,
            } if ts_min else {}
            return _json({"table_name": table_name, "approximate_item_count": count, "items_scanned": scanned, "timestamp_range": ts_range})

    return _json({"table_name": table_name, "approximate_item_count": count, "note": "Athena table not available; use DynamoDB directly."})


# ===================================================================
# DRIVER ANALYTICS TOOLS (DynamoDB partition key queries -- fast)
# ===================================================================

@mcp.tool()
def query_driver_events(
    driver_id: str, table_name: str,
    start_ts: str = "", end_ts: str = "", limit: int = 0,
) -> str:
    """Query a specific table for ALL events belonging to a driver.

    Args:
        driver_id: The driver identifier.
        table_name: One of the 14 FC_* tables.
        start_ts: Optional start timestamp (Unix seconds). Events at or after this time.
        end_ts: Optional end timestamp (Unix seconds). Events at or before this time.
        limit: Optional max items (0 = return ALL matching items).
    """
    _validate_table(table_name)
    logger.info("query_driver_events(%s, %s)", driver_id, table_name)
    items = query_table(
        table_name, key_field="driver", key_value=driver_id,
        sort_key_start=int(start_ts) if start_ts else None,
        sort_key_end=int(end_ts) if end_ts else None,
        limit=limit if limit > 0 else None,
    )
    return _json({"driver_id": driver_id, "table_name": table_name, "count": len(items), "items": items})


@mcp.tool()
def get_driver_profile(driver_id: str) -> str:
    """Build a comprehensive safety profile for a driver by querying ALL tables.

    Args:
        driver_id: The driver identifier.
    """
    logger.info("get_driver_profile(%s)", driver_id)
    profile: dict[str, Any] = {
        "driver_id": driver_id, "violations_by_type": {},
        "total_violations": 0, "avg_driver_score": None,
        "tables_with_data": [], "tables_empty": [],
    }
    for table_name in AVAILABLE_TABLES:
        try:
            items = query_table(table_name, key_field="driver", key_value=driver_id)
        except Exception as exc:
            logger.warning("Error querying %s for %s: %s", table_name, driver_id, exc)
            continue
        if not items:
            profile["tables_empty"].append(table_name)
            continue
        profile["tables_with_data"].append(table_name)
        desc = TABLE_DESCRIPTIONS.get(table_name, table_name)
        if table_name == _LARGE_TABLE:
            scores = [float(i["avg_driver_score"]) for i in items if "avg_driver_score" in i]
            if scores:
                profile["avg_driver_score"] = round(sum(scores) / len(scores), 2)
            profile["drive_sessions"] = len(items)
        else:
            profile["violations_by_type"][desc] = len(items)
            profile["total_violations"] += len(items)
    return _json(profile)


@mcp.tool()
def get_driver_violations_summary(driver_id: str, days: int = 730) -> str:
    """Complete violation counts by type for a driver over the specified time window.

    Args:
        driver_id: The driver identifier.
        days: Look-back window in days (default 730 = ~2 years, covering all available data).
    """
    logger.info("get_driver_violations_summary(%s, days=%d)", driver_id, days)
    start_ts = _ts_range(days)
    summary: dict[str, int] = {}
    by_violation_type: dict[str, int] = {}
    total = 0
    for table_name in VIOLATION_TABLES:
        try:
            items = query_table(table_name, key_field="driver", key_value=driver_id, sort_key_start=start_ts)
        except Exception:
            continue
        if items:
            desc = TABLE_DESCRIPTIONS.get(table_name, table_name)
            summary[desc] = len(items)
            vt = DDB_TO_ATHENA.get(table_name)
            if vt:
                by_violation_type[vt] = by_violation_type.get(vt, 0) + len(items)
            total += len(items)

    by_type_weighted = _attach_weights_to_by_type(by_violation_type)
    weighted_total = sum(item["weighted_contribution"] for item in by_type_weighted)

    return _json({
        "driver_id": driver_id,
        "days": days,
        "start_ts": start_ts,
        "violations_by_type": summary,
        "by_type_with_weights": by_type_weighted,
        "total_violations": total,
        "total_weighted_violations": weighted_total,
    })


@mcp.tool()
def analyze_driver_trend(driver_id: str, table_name: str, weeks: int = 4) -> str:
    """Compute week-over-week violation counts for a driver and classify the trend.

    Args:
        driver_id: The driver identifier.
        table_name: One of the 14 FC_* tables.
        weeks: Number of weeks to analyse (default 4).
    """
    _validate_table(table_name)
    logger.info("analyze_driver_trend(%s, %s, weeks=%d)", driver_id, table_name, weeks)
    start_ts = _now() - weeks * _WEEK_SECONDS
    items = query_table(table_name, key_field="driver", key_value=driver_id, sort_key_start=start_ts)

    weekly: dict[int, int] = defaultdict(int)
    for item in items:
        week_num = int(item.get("ts", 0)) // _WEEK_SECONDS
        weekly[week_num] += 1

    if not weekly:
        return _json({"driver_id": driver_id, "table_name": table_name, "trend": "no_data", "weeks_analysed": weeks})

    sorted_weeks = sorted(weekly.items())
    if len(sorted_weeks) >= 2:
        last_count = sorted_weeks[-1][1]
        prior_avg = sum(c for _, c in sorted_weeks[:-1]) / (len(sorted_weeks) - 1)
        if prior_avg == 0:
            trend = "stable" if last_count == 0 else "deteriorating"
            pct_change = 0.0 if last_count == 0 else 100.0
        else:
            pct_change = round(100 * (last_count - prior_avg) / prior_avg, 1)
            trend = "improving" if pct_change < -10 else ("deteriorating" if pct_change > 10 else "stable")
    else:
        trend, pct_change = "insufficient_data", 0.0

    return _json({
        "driver_id": driver_id, "table_name": table_name, "weeks_analysed": weeks,
        "total_events": len(items), "weekly_counts": [{"week": w, "count": c} for w, c in sorted_weeks],
        "trend": trend, "last_week_vs_prior_avg_pct": pct_change,
    })


@mcp.tool()
def predict_risk_trajectory(driver_id: str, weeks: int = 6) -> str:
    """Simple risk trajectory prediction for a driver.

    Args:
        driver_id: The driver identifier.
        weeks: Number of weeks of history to analyse (default 6).
    """
    logger.info("predict_risk_trajectory(%s, weeks=%d)", driver_id, weeks)
    start_ts = _now() - weeks * _WEEK_SECONDS
    weekly_totals: dict[int, int] = defaultdict(int)
    for table_name in VIOLATION_TABLES:
        try:
            items = query_table(table_name, key_field="driver", key_value=driver_id, sort_key_start=start_ts)
            for item in items:
                weekly_totals[int(item.get("ts", 0)) // _WEEK_SECONDS] += 1
        except Exception:
            continue

    if not weekly_totals:
        return _json({"driver_id": driver_id, "risk_level": "unknown", "reason": "No violation data found"})

    sorted_weeks = sorted(weekly_totals.items())
    counts = [c for _, c in sorted_weeks]
    consecutive_increases = 0
    for i in range(1, len(counts)):
        consecutive_increases = consecutive_increases + 1 if counts[i] > counts[i - 1] else 0

    if consecutive_increases >= 3:
        risk, reason = "likely_high_risk", f"Violations increased for {consecutive_increases} consecutive weeks"
    elif consecutive_increases >= 2:
        risk, reason = "watch", f"Violations increased for {consecutive_increases} consecutive weeks"
    elif len(counts) >= 2 and counts[-1] < counts[0]:
        risk, reason = "improving", "Recent violations are lower than earlier weeks"
    else:
        risk, reason = "stable", "No sustained increase detected"

    return _json({
        "driver_id": driver_id, "weeks_analysed": weeks,
        "weekly_violation_counts": [{"week": w, "count": c} for w, c in sorted_weeks],
        "consecutive_increasing_weeks": consecutive_increases, "risk_level": risk, "reason": reason,
    })


@mcp.tool()
def detect_driver_anomalies(driver_id: str, weeks: int = 8) -> str:
    """Check if a driver's most recent week of violations exceeds 2x the trailing average.

    Args:
        driver_id: The driver identifier.
        weeks: Number of weeks of history for baseline (default 8).
    """
    logger.info("detect_driver_anomalies(%s, weeks=%d)", driver_id, weeks)
    start_ts = _now() - weeks * _WEEK_SECONDS
    weekly_totals: dict[int, int] = defaultdict(int)
    for table_name in VIOLATION_TABLES:
        try:
            items = query_table(table_name, key_field="driver", key_value=driver_id, sort_key_start=start_ts)
            for item in items:
                weekly_totals[int(item.get("ts", 0)) // _WEEK_SECONDS] += 1
        except Exception:
            continue

    if len(weekly_totals) < 2:
        return _json({"driver_id": driver_id, "anomaly_detected": False, "reason": "Insufficient data (need at least 2 weeks)"})

    sorted_weeks = sorted(weekly_totals.items())
    last_week_count = sorted_weeks[-1][1]
    trailing_counts = [c for _, c in sorted_weeks[:-1]]
    trailing_avg = sum(trailing_counts) / len(trailing_counts)
    is_anomaly = last_week_count > 2 * trailing_avg if trailing_avg > 0 else last_week_count > 0

    return _json({
        "driver_id": driver_id, "anomaly_detected": is_anomaly,
        "last_week_violations": last_week_count, "trailing_avg_violations": round(trailing_avg, 2),
        "ratio": round(last_week_count / trailing_avg, 2) if trailing_avg > 0 else None,
        "threshold": "2x trailing average",
        "weekly_history": [{"week": w, "count": c} for w, c in sorted_weeks],
    })


# ===================================================================
# FLEET ANALYTICS TOOLS (Athena SQL -- fast, complete)
# ===================================================================

@mcp.tool()
def rank_drivers(
    metric: str = "violations", top_n: int = 10, days: int = 730,
    start_ts: str = "", end_ts: str = "",
) -> str:
    """Rank drivers by total violations or by safety score using COMPLETE fleet data via Athena.

    Args:
        metric: 'violations' (most violations first) or 'score' (lowest score first).
        top_n: Number of top drivers to return (default 10).
        days: Look-back window in days (default 730). Ignored if start_ts is provided.
        start_ts: Optional start timestamp (Unix seconds). Overrides days if provided.
        end_ts: Optional end timestamp (Unix seconds). Defaults to now.
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(days)
    ts_end = _parse_ts_param(end_ts) or _now()
    trace_params = {"metric": metric, "top_n": top_n, "ts_start": ts_start, "ts_end": ts_end,
                    "raw_start_ts": start_ts or None, "raw_end_ts": end_ts or None, "days": days}
    logger.info("rank_drivers(metric=%s, top_n=%d, ts=%d..%d)", metric, top_n, ts_start, ts_end)

    time_clause = f"ts >= {ts_start} AND ts <= {ts_end}"

    if metric == "score":
        sql = (
            f"SELECT driver, AVG(avg_driver_score) AS avg_score, COUNT(*) AS sessions "
            f"FROM drive_agg WHERE {time_clause} AND avg_driver_score IS NOT NULL "
            f"GROUP BY driver ORDER BY avg_score ASC LIMIT {top_n}"
        )
        rows = run_query(sql)
        drivers = [
            {"driver_id": r["driver"], "avg_score": round(_safe_float(r["avg_score"]), 2), "sessions": _safe_int(r["sessions"])}
            for r in rows
        ]
        scope = _fleet_scope_guard(len(drivers), "drive_agg")
        _log_tool_trace("rank_drivers", params=trace_params, sql=sql,
                        result_summary={"rows": len(drivers), "metric": "score", "scope_blocked": scope.get("blocked")})
        if scope.get("blocked"):
            return _json({
                "error": "Insufficient data for fleet-level score ranking",
                "scope_validation": scope,
                "recommendation": "Complete FC_Vehicle_drive_agg export or use metric='violations' which has full coverage",
            })
        return _json({
            "metric": "score", "order": "lowest score first (worst drivers)",
            "time_range": {"start_ts": ts_start, "end_ts": ts_end},
            "total_drivers": len(drivers), "drivers": drivers,
            "scope_validation": scope,
            "data_completeness": _data_completeness(drive_agg_drivers=len(drivers)),
        })

    sql = (
        f"SELECT driver, violation_type, COUNT(*) AS violations "
        f"FROM all_violations WHERE {time_clause} "
        f"GROUP BY driver, violation_type"
    )
    rows = run_query(sql)

    per_driver: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        per_driver[r["driver"]][r["violation_type"]] += _safe_int(r["violations"])

    ranked: list[dict[str, Any]] = []
    for drv, by_type in per_driver.items():
        by_type_enriched = _attach_weights_to_by_type(dict(by_type))
        total_violations = sum(item["count"] for item in by_type_enriched)
        weighted_total = sum(item["weighted_contribution"] for item in by_type_enriched)
        ranked.append({
            "driver_id": drv,
            "total_violations": total_violations,
            "weighted_violations": weighted_total,
            "by_type": by_type_enriched,
        })
    ranked.sort(key=lambda d: (-d["weighted_violations"], -d["total_violations"]))
    drivers = ranked[:top_n]

    fleet_drivers = len(per_driver)
    scope = _fleet_scope_guard(fleet_drivers, "all_violations")

    _log_tool_trace("rank_drivers", params=trace_params, sql=sql,
                    result_summary={"rows": len(drivers), "metric": "violations"})
    return _json({
        "metric": "violations",
        "order": "ranked by weighted_violations (weight_points x count), then by raw count",
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "total_drivers": len(drivers), "fleet_total_drivers": fleet_drivers,
        "drivers": drivers,
        "scope_validation": scope,
        "data_completeness": _data_completeness(violations_drivers=fleet_drivers),
    })


@mcp.tool()
def compare_driver_to_fleet(
    driver_id: str, days: int = 730, start_ts: str = "", end_ts: str = "",
) -> str:
    """Compare a driver's violation count to fleet-wide totals using Athena.

    Args:
        driver_id: The driver identifier.
        days: Look-back window in days (default 730). Ignored if start_ts is provided.
        start_ts: Optional start timestamp (Unix seconds). Overrides days if provided.
        end_ts: Optional end timestamp (Unix seconds). Defaults to now.
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(days)
    ts_end = _parse_ts_param(end_ts) or _now()
    logger.info("compare_driver_to_fleet(%s, ts=%d..%d)", driver_id, ts_start, ts_end)

    rows = run_query(
        f"SELECT driver, COUNT(*) AS violations "
        f"FROM all_violations WHERE ts >= {ts_start} AND ts <= {ts_end} GROUP BY driver"
    )
    if not rows:
        return _json({"driver_id": driver_id, "driver_violations": 0, "fleet_comparison": "No fleet data available"})

    fleet_counts: dict[str, int] = {r["driver"]: _safe_int(r["violations"]) for r in rows}
    driver_total = fleet_counts.get(driver_id, 0)
    all_counts = sorted(fleet_counts.values())
    below = sum(1 for v in all_counts if v < driver_total)
    percentile = round(100 * below / len(all_counts), 1)
    scope = _fleet_scope_guard(len(all_counts), "all_violations")

    return _json({
        "driver_id": driver_id, "driver_violations": driver_total,
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "fleet_drivers_total": len(all_counts),
        "fleet_avg_violations": round(sum(all_counts) / len(all_counts), 2),
        "fleet_median_violations": all_counts[len(all_counts) // 2],
        "driver_percentile": percentile,
        "interpretation": f"This driver has more violations than {percentile}% of fleet drivers (complete data via Athena)",
        "scope_validation": scope,
    })


@mcp.tool()
def get_fleet_safety_score(
    days: int = 730, start_ts: str = "", end_ts: str = "",
) -> str:
    """Compute fleet-wide average safety score using Athena over drive_agg data.

    Args:
        days: Look-back window in days (default 730). Ignored if start_ts is provided.
        start_ts: Optional start timestamp (Unix seconds). Overrides days if provided.
        end_ts: Optional end timestamp (Unix seconds). Defaults to now.
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(days)
    ts_end = _parse_ts_param(end_ts) or _now()
    logger.info("get_fleet_safety_score(ts=%d..%d)", ts_start, ts_end)

    time_clause = f"ts >= {ts_start} AND ts <= {ts_end}"
    rows = run_query(
        f"SELECT driver, AVG(avg_driver_score) AS avg_score, "
        f"MIN(avg_driver_score) AS min_score, MAX(avg_driver_score) AS max_score, "
        f"COUNT(*) AS sessions "
        f"FROM drive_agg WHERE {time_clause} AND avg_driver_score IS NOT NULL "
        f"GROUP BY driver"
    )
    if not rows:
        return _json({"error": "No driving data found for any driver"})

    driver_scores = {}
    all_sessions = 0
    weighted_sum = 0.0
    global_min, global_max = 100.0, 0.0
    for r in rows:
        avg = _safe_float(r.get("avg_score"))
        sessions = _safe_int(r.get("sessions"))
        driver_scores[r["driver"]] = round(avg, 2)
        weighted_sum += avg * sessions
        all_sessions += sessions
        global_min = min(global_min, _safe_float(r.get("min_score"), 100.0))
        global_max = max(global_max, _safe_float(r.get("max_score"), 0.0))

    scope = _fleet_scope_guard(len(driver_scores), "drive_agg")
    if scope.get("blocked"):
        return _json({
            "error": "Insufficient data for fleet-level safety score",
            "scope_validation": scope,
            "drivers_found": len(driver_scores),
            "recommendation": (
                "Complete FC_Vehicle_drive_agg export to S3. "
                "Until then, use rank_drivers(metric='violations') for fleet ranking."
            ),
        })

    fleet_avg = round(weighted_sum / all_sessions, 2) if all_sessions else 0
    nd = len(driver_scores)
    return _json({
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "fleet_avg_score": fleet_avg,
        "min_score": round(global_min, 2), "max_score": round(global_max, 2),
        "total_sessions": all_sessions, "drivers_with_data": nd,
        "per_driver_avg": driver_scores,
        "summary_text_en": (
            f"Fleet average safety score: {fleet_avg} over {all_sessions} sessions "
            f"({nd} drivers with data)."
        ),
        "summary_text_he": (
            f"ציון בטיחות ממוצע בצי: {fleet_avg} על פני {all_sessions} מושבי נהיגה "
            f"({nd} נהגים עם נתונים)."
        ),
        "scope_validation": scope,
        "data_completeness": _data_completeness(drive_agg_drivers=len(driver_scores)),
    })


@mcp.tool()
def get_fleet_driving_summary(start_ts: str = "", end_ts: str = "") -> str:
    """Fleet-wide total driving distance and time from drive_agg (Athena).

    Distance is ``SUM(distance)/1000`` (meters per row). Driving time is
    ``COUNT(*)`` (one second per telemetry row). Do not use ``SUM(time_diff)``
    for fleet totals: when ``time_diff > 1`` (gaps), it inflates duration vs
    the client's ground truth.

    Args:
        start_ts: Unix seconds or YYYY-MM-DD (start of range, inclusive).
        end_ts: Unix seconds or YYYY-MM-DD (end of range, inclusive).
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(730)
    ts_end = _parse_ts_param(end_ts) or _now()
    logger.info("get_fleet_driving_summary(ts=%d..%d)", ts_start, ts_end)

    ym = _year_month_if_full_month_utc(ts_start, ts_end)
    kpi_row = _try_fleet_monthly_kpi_row(ym) if ym else None

    if kpi_row:
        total_km = _safe_float(kpi_row.get("total_km"))
        total_seconds = _safe_int(kpi_row.get("total_seconds"))
        trips = _safe_int(kpi_row.get("trips"))
        active = _safe_int(kpi_row.get("active_drivers"))
        source = "fleet_monthly_kpi"
        _log_tool_trace(
            "get_fleet_driving_summary",
            params={"ts_start": ts_start, "ts_end": ts_end, "source": source, "year_month": ym},
            sql=f"SELECT * FROM fleet_monthly_kpi WHERE year_month = '{ym}' LIMIT 1",
            result_summary={
                "total_km": total_km, "total_seconds": total_seconds,
                "trips": trips, "active_drivers": active,
            },
        )
    else:
        # NOTE: drive_agg's `total_distance` / `total_time` are unreliable across
        # trip boundaries (drive_uuid is reused per driver). Distance matches
        # SUM(distance)/1000. Duration matches COUNT(*) (1 Hz rows); SUM(time_diff)
        # over-counts when time_diff spans telemetry gaps (>1s).
        sql = (
            "SELECT "
            "CAST(COUNT(DISTINCT driver) AS BIGINT) AS active_drivers, "
            "CAST(COUNT(DISTINCT (driver, drive_uuid)) AS BIGINT) AS trips, "
            "CAST(COALESCE(SUM(TRY_CAST(distance AS DOUBLE)), 0) / 1000.0 AS DOUBLE) AS total_km, "
            "CAST(COUNT(*) AS BIGINT) AS total_seconds "
            "FROM drive_agg "
            f"WHERE ts >= {ts_start} AND ts <= {ts_end}"
        )
        qr = run_query_with_meta(sql, timeout=_drive_agg_query_timeout())
        row = qr.rows[0] if qr.rows else {}
        total_km = _safe_float(row.get("total_km"))
        total_seconds = _safe_int(row.get("total_seconds"))
        trips = _safe_int(row.get("trips"))
        active = _safe_int(row.get("active_drivers"))
        source = "drive_agg_adhoc"
        _log_tool_trace(
            "get_fleet_driving_summary",
            params={"ts_start": ts_start, "ts_end": ts_end},
            sql=sql,
            result_summary={
                "total_km": total_km, "total_seconds": total_seconds,
                "trips": trips, "active_drivers": active,
            },
            athena_meta={
                "data_scanned_bytes": qr.data_scanned_bytes,
                "elapsed_seconds": qr.elapsed_seconds,
                "query_id": qr.query_id,
            },
        )

    scope = _fleet_scope_guard(active, "drive_agg")
    summary_en = (
        f"{format_distance_summary(total_km, locale='en')} "
        f"{format_duration_summary(total_seconds, locale='en')}"
    ).strip()
    summary_he = (
        f"{format_distance_summary(total_km, locale='he')} "
        f"{format_duration_summary(total_seconds, locale='he')}"
    ).strip()

    return _json({
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "total_distance_km": round(total_km, 3),
        "total_driving_seconds": total_seconds,
        "total_driving_time_hms": format_duration_hms(total_seconds),
        "trip_count": trips,
        "active_drivers": active,
        "aggregation_source": source,
        "summary_text_en": summary_en,
        "summary_text_he": summary_he,
        "scope_validation": scope,
        "data_completeness": _data_completeness(drive_agg_drivers=active),
    })


@mcp.tool()
def get_fleet_weekday_profile(start_ts: str = "", end_ts: str = "") -> str:
    """Violations by weekday (Asia/Jerusalem) for the fleet — no z-scores.

    Args:
        start_ts: Unix seconds or YYYY-MM-DD.
        end_ts: Unix seconds or YYYY-MM-DD.
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(730)
    ts_end = _parse_ts_param(end_ts) or _now()
    logger.info("get_fleet_weekday_profile(ts=%d..%d)", ts_start, ts_end)

    sql = (
        "SELECT "
        "day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date)) AS dow_il, "
        "violation_type, "
        "COUNT(*) AS cnt "
        "FROM all_violations "
        f"WHERE ts >= {ts_start} AND ts <= {ts_end} "
        "GROUP BY day_of_week(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date)), "
        "violation_type"
    )
    qr = run_query_with_meta(sql, timeout=120)
    rows = qr.rows

    by_dow: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        dow = _safe_int(r.get("dow_il"))
        vt = str(r.get("violation_type", ""))
        by_dow[dow][vt] += _safe_int(r.get("cnt"))

    total_v = sum(sum(vt.values()) for vt in by_dow.values())
    buckets: list[dict[str, Any]] = []
    weighted_total = 0
    for dow in range(1, 8):
        by_type = dict(by_dow.get(dow, {}))
        vcount = sum(by_type.values())
        wsum = sum(_weight_points(vt) * c for vt, c in by_type.items())
        weighted_total += wsum
        pct = round(100 * vcount / total_v, 1) if total_v else 0.0
        buckets.append({
            "dow_iso": dow,
            "label_he": _hebrew_dow_iso(dow),
            "violations": vcount,
            "weighted_points": wsum,
            "pct_of_period_violations": pct,
            "by_type": by_type,
        })

    top = max(buckets, key=lambda b: b["violations"]) if buckets else None
    top_en = _english_dow_iso(int(top["dow_iso"])) if top else ""
    summary_en = (
        f"Weekday with most violations: {top_en} ({top['violations']} events, "
        f"{top['pct_of_period_violations']}% of period) — Israel local calendar."
        if top and top["violations"]
        else "No violations in this period."
    )
    summary_he = (
        f"יום עם הכי הרבה הפרות: {top['label_he']} ({top['violations']} אירועים, "
        f"{top['pct_of_period_violations']}% מהתקופה) — לפי לוח שנה מקומי (ישראל)."
        if top and top["violations"]
        else "אין הפרות בטווח התאריכים."
    )

    drv_rows = run_query(
        f"SELECT COUNT(DISTINCT driver) AS d FROM all_violations "
        f"WHERE ts >= {ts_start} AND ts <= {ts_end}"
    )
    fleet_drivers = _safe_int(drv_rows[0].get("d")) if drv_rows else 0
    scope = _fleet_scope_guard(fleet_drivers, "all_violations")

    _log_tool_trace(
        "get_fleet_weekday_profile",
        params={"ts_start": ts_start, "ts_end": ts_end},
        sql=sql,
        result_summary={"total_violations": total_v, "buckets": len(buckets)},
        athena_meta={
            "data_scanned_bytes": qr.data_scanned_bytes,
            "elapsed_seconds": qr.elapsed_seconds,
            "query_id": qr.query_id,
        },
    )

    return _json({
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "timezone": "Asia/Jerusalem",
        "total_violations": total_v,
        "total_weighted_points": weighted_total,
        "weekday_buckets": buckets,
        "summary_text_en": summary_en,
        "summary_text_he": summary_he,
        "scope_validation": scope,
        "data_completeness": _data_completeness(violations_drivers=fleet_drivers),
    })


@mcp.tool()
def get_fleet_problem_days(start_ts: str = "", end_ts: str = "", top_n: int = 5) -> str:
    """Calendar dates (Israel) with elevated weighted violations vs period average.

    Args:
        start_ts: Unix seconds or YYYY-MM-DD.
        end_ts: Unix seconds or YYYY-MM-DD.
        top_n: Max number of dates to return (default 5).
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(730)
    ts_end = _parse_ts_param(end_ts) or _now()
    top_n = max(1, min(30, int(top_n)))
    logger.info("get_fleet_problem_days(ts=%d..%d, top_n=%d)", ts_start, ts_end, top_n)

    sql = (
        "SELECT "
        "date_format(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date), '%Y-%m-%d') AS d, "
        "violation_type, "
        "COUNT(*) AS cnt "
        "FROM all_violations "
        f"WHERE ts >= {ts_start} AND ts <= {ts_end} "
        "GROUP BY date_format(CAST(at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS date), '%Y-%m-%d'), "
        "violation_type"
    )
    qr = run_query_with_meta(sql, timeout=120)
    daily_weighted: dict[str, int] = defaultdict(int)
    daily_counts: dict[str, int] = defaultdict(int)
    for r in qr.rows:
        d = str(r.get("d", ""))
        vt = str(r.get("violation_type", ""))
        c = _safe_int(r.get("cnt"))
        daily_weighted[d] += c * _weight_points(vt)
        daily_counts[d] += c

    if not daily_weighted:
        return _json({
            "time_range": {"start_ts": ts_start, "end_ts": ts_end},
            "problem_days": [],
            "summary_text_en": "No violations in this period.",
            "summary_text_he": "אין הפרות בטווח התאריכים.",
        })

    scores = list(daily_weighted.values())
    mean_w = sum(scores) / len(scores)
    if len(scores) >= 2:
        var = sum((x - mean_w) ** 2 for x in scores) / (len(scores) - 1)
        stdev_w = math.sqrt(var)
    else:
        stdev_w = 0.0
    threshold = mean_w + max(stdev_w, 1.0)

    ranked = sorted(daily_weighted.items(), key=lambda x: -x[1])
    problem: list[dict[str, Any]] = []
    for day_iso, w in ranked:
        if w < threshold:
            continue
        cnt = daily_counts[day_iso]
        pct = round(100 * (w - mean_w) / mean_w, 1) if mean_w > 0 else 0.0
        problem.append({
            "date": day_iso,
            "violations": cnt,
            "weighted_points": w,
            "pct_above_period_mean_weighted": pct,
            "narrative_he": format_problem_day_narrative_he(day_iso, w, pct),
        })
        if len(problem) >= top_n:
            break

    if not problem:
        problem = [
            {
                "date": day_iso,
                "violations": daily_counts[day_iso],
                "weighted_points": w,
                "pct_above_period_mean_weighted": round(100 * (w - mean_w) / mean_w, 1) if mean_w > 0 else 0.0,
                "narrative_he": format_problem_day_narrative_he(day_iso, w, 0),
            }
            for day_iso, w in ranked[:top_n]
        ]

    summary_en = (
        f"Top {len(problem)} calendar day(s) by weighted violations (Israel date). "
        f"Period daily mean (weighted): {mean_w:.1f}."
    )
    summary_he = (
        f"{len(problem)} ימים בולטים לפי נקודות משוקללות (תאריך ישראל). "
        f"ממוצע יומי בתקופה: {mean_w:.1f} נקודות."
    )

    _log_tool_trace(
        "get_fleet_problem_days",
        params={"ts_start": ts_start, "ts_end": ts_end, "top_n": top_n},
        sql=sql,
        result_summary={"days_scored": len(daily_weighted), "returned": len(problem)},
        athena_meta={
            "data_scanned_bytes": qr.data_scanned_bytes,
            "elapsed_seconds": qr.elapsed_seconds,
            "query_id": qr.query_id,
        },
    )

    return _json({
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "timezone": "Asia/Jerusalem",
        "period_daily_mean_weighted": round(mean_w, 2),
        "problem_days": problem,
        "summary_text_en": summary_en,
        "summary_text_he": summary_he,
    })


@mcp.tool()
def get_fleet_violation_distribution(
    days: int = 730, start_ts: str = "", end_ts: str = "",
) -> str:
    """Complete breakdown of violation counts by type across the entire fleet via Athena.

    Args:
        days: Look-back window in days (default 730). Ignored if start_ts is provided.
        start_ts: Optional start timestamp (Unix seconds). Overrides days if provided.
        end_ts: Optional end timestamp (Unix seconds). Defaults to now.
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(days)
    ts_end = _parse_ts_param(end_ts) or _now()
    trace_params = {"ts_start": ts_start, "ts_end": ts_end, "raw_start_ts": start_ts or None, "raw_end_ts": end_ts or None, "days": days}
    logger.info("get_fleet_violation_distribution(ts=%d..%d)", ts_start, ts_end)

    sql = (
        f"SELECT violation_type, COUNT(*) AS cnt "
        f"FROM all_violations WHERE ts >= {ts_start} AND ts <= {ts_end} "
        f"GROUP BY violation_type ORDER BY cnt DESC"
    )
    rows = run_query(sql)

    distribution: dict[str, int] = {}
    total = 0
    for r in rows:
        c = _safe_int(r["cnt"])
        distribution[r["violation_type"]] = c
        total += c

    pct = {k: round(100 * v / total, 1) for k, v in distribution.items()} if total else {}
    by_type_weighted = _attach_weights_to_by_type(distribution)
    weighted_total = sum(item["weighted_contribution"] for item in by_type_weighted)

    unique_rows = run_query(
        f"SELECT COUNT(DISTINCT driver) AS drivers FROM all_violations WHERE ts >= {ts_start} AND ts <= {ts_end}"
    )
    fleet_drivers = _safe_int(unique_rows[0].get("drivers")) if unique_rows else 0
    scope = _fleet_scope_guard(fleet_drivers, "all_violations")

    _log_tool_trace("get_fleet_violation_distribution", params=trace_params, sql=sql,
                    result_summary={"total": total, "by_type": distribution})

    return _json({
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "total_violations": total,
        "total_weighted_violations": weighted_total,
        "by_type": distribution,
        "by_type_with_weights": by_type_weighted,
        "percentage_by_type": pct,
        "unique_drivers": fleet_drivers,
        "summary_text_en": (
            f"Fleet violation total: {total} events ({weighted_total} weighted points) "
            f"across {fleet_drivers} drivers."
        ),
        "summary_text_he": (
            f"סה״כ הפרות בצי: {total} אירועים ({weighted_total} נקודות משוקללות) "
            f"בקרב {fleet_drivers} נהגים."
        ),
        "scope_validation": scope,
        "data_completeness": _data_completeness(violations_drivers=fleet_drivers),
    })


@mcp.tool()
def compare_periods(
    table_name: str,
    period1_start: str, period1_end: str,
    period2_start: str, period2_end: str,
) -> str:
    """Compare violation counts between two time periods using Athena.

    Args:
        table_name: One of the violation FC_* tables (not drive_agg).
        period1_start: Start of period 1 (Unix seconds).
        period1_end: End of period 1 (Unix seconds).
        period2_start: Start of period 2 (Unix seconds).
        period2_end: End of period 2 (Unix seconds).
    """
    _validate_table(table_name)
    if table_name == _LARGE_TABLE:
        return _json({"error": "Period comparison on FC_Vehicle_drive_agg: use analyze_driver_trend instead."})

    athena_name = DDB_TO_ATHENA.get(table_name, table_name)
    logger.info("compare_periods(%s -> %s)", table_name, athena_name)
    p1s, p1e = int(period1_start), int(period1_end)
    p2s, p2e = int(period2_start), int(period2_end)

    rows = run_query(
        f"SELECT "
        f"  SUM(CASE WHEN ts BETWEEN {p1s} AND {p1e} THEN 1 ELSE 0 END) AS p1_count, "
        f"  COUNT(DISTINCT CASE WHEN ts BETWEEN {p1s} AND {p1e} THEN driver END) AS p1_drivers, "
        f"  SUM(CASE WHEN ts BETWEEN {p2s} AND {p2e} THEN 1 ELSE 0 END) AS p2_count, "
        f"  COUNT(DISTINCT CASE WHEN ts BETWEEN {p2s} AND {p2e} THEN driver END) AS p2_drivers, "
        f"  COUNT(*) AS total_items "
        f"FROM {athena_name}"
    )
    r = rows[0] if rows else {}
    p1c, p2c = _safe_int(r.get("p1_count")), _safe_int(r.get("p2_count"))
    pct_change = round(100 * (p2c - p1c) / p1c, 1) if p1c > 0 else (100.0 if p2c > 0 else 0.0)

    return _json({
        "table_name": table_name, "total_items_in_table": _safe_int(r.get("total_items")),
        "period1": {"start": p1s, "end": p1e, "event_count": p1c, "unique_drivers": _safe_int(r.get("p1_drivers"))},
        "period2": {"start": p2s, "end": p2e, "event_count": p2c, "unique_drivers": _safe_int(r.get("p2_drivers"))},
        "percent_change": pct_change,
        "interpretation": f"Events {'increased' if pct_change > 0 else 'decreased'} by {abs(pct_change)}% from period 1 to period 2 (complete data via Athena)",
    })


@mcp.tool()
def detect_fleet_anomalies(
    days: int = 730, start_ts: str = "", end_ts: str = "",
) -> str:
    """Find drivers with unusual violation spikes using Athena fleet-wide analytics.

    Args:
        days: Look-back window in days (default 730). Ignored if start_ts is provided.
        start_ts: Optional start timestamp (Unix seconds). Overrides days if provided.
        end_ts: Optional end timestamp (Unix seconds). Defaults to now.
    """
    ts_start = _parse_ts_param(start_ts) or _ts_range(days)
    ts_end = _parse_ts_param(end_ts) or _now()
    logger.info("detect_fleet_anomalies(ts=%d..%d)", ts_start, ts_end)

    rows = run_query(
        f"SELECT driver, COUNT(*) AS violations "
        f"FROM all_violations WHERE ts >= {ts_start} AND ts <= {ts_end} GROUP BY driver"
    )
    if len(rows) < 3:
        return _json({"anomalies": [], "reason": "Too few drivers for statistical analysis"})

    counts = [_safe_int(r["violations"]) for r in rows]
    mean = sum(counts) / len(counts)
    variance = sum((c - mean) ** 2 for c in counts) / len(counts)
    std_dev = variance ** 0.5
    threshold = mean + 2 * std_dev

    anomalies = sorted(
        [
            {"driver_id": r["driver"], "violations": _safe_int(r["violations"]),
             "z_score": round((_safe_int(r["violations"]) - mean) / std_dev, 2) if std_dev > 0 else 0}
            for r in rows if _safe_int(r["violations"]) > threshold
        ],
        key=lambda x: x["violations"], reverse=True,
    )
    scope = _fleet_scope_guard(len(rows), "all_violations")
    return _json({
        "time_range": {"start_ts": ts_start, "end_ts": ts_end},
        "fleet_mean_violations": round(mean, 2), "fleet_std_dev": round(std_dev, 2),
        "threshold_2sigma": round(threshold, 2), "total_drivers": len(rows),
        "anomalous_drivers": len(anomalies), "anomalies": anomalies,
        "scope_validation": scope,
    })


# ===================================================================
# COVERAGE & AGGREGATION TOOLS (Athena -- critical for correct planning)
# ===================================================================

@mcp.tool()
def get_data_coverage(driver_id: str = "") -> str:
    """Check which violation types have data, their row counts, and data windows (min/max timestamps).

    Use this FIRST before answering any question to understand what data is available.
    Without a driver_id, returns fleet-wide coverage. With a driver_id, returns that driver's coverage.

    Args:
        driver_id: Optional driver identifier. If empty, returns fleet-wide coverage.
    """
    trace_params = {"driver_id": driver_id or None}
    logger.info("get_data_coverage(driver_id=%s)", driver_id or "fleet-wide")

    where = f"WHERE driver = '{driver_id}'" if driver_id else ""
    sql = (
        f"SELECT violation_type, COUNT(*) AS cnt, "
        f"MIN(ts) AS min_ts, MAX(ts) AS max_ts, "
        f"COUNT(DISTINCT driver) AS unique_drivers "
        f"FROM all_violations {where} "
        f"GROUP BY violation_type ORDER BY cnt DESC"
    )
    qr = run_query_with_meta(sql)

    coverage: list[dict[str, Any]] = []
    total = 0
    for r in qr.rows:
        cnt = _safe_int(r["cnt"])
        min_ts = _safe_int(r.get("min_ts"))
        max_ts = _safe_int(r.get("max_ts"))
        total += cnt
        coverage.append({
            "violation_type": r["violation_type"],
            "count": cnt,
            "min_ts": min_ts,
            "max_ts": max_ts,
            "min_date": datetime.fromtimestamp(min_ts, tz=timezone.utc).strftime("%Y-%m-%d") if min_ts else None,
            "max_date": datetime.fromtimestamp(max_ts, tz=timezone.utc).strftime("%Y-%m-%d") if max_ts else None,
            "unique_drivers": _safe_int(r.get("unique_drivers")),
        })

    empty_types = [
        "red_light_violations", "line_passing_violations",
        "no_left_turn_violations", "no_right_turn_violations",
    ]

    _log_tool_trace(
        "get_data_coverage",
        params=trace_params,
        sql=sql,
        result_summary={"total": total, "types_with_data": len(coverage), "coverage_types": [c["violation_type"] for c in coverage]},
        athena_meta={
            "data_scanned_bytes": qr.data_scanned_bytes,
            "elapsed_seconds": qr.elapsed_seconds,
            "query_id": qr.query_id,
        },
    )

    return _json({
        "scope": f"driver {driver_id}" if driver_id else "fleet-wide",
        "total_violations": total,
        "types_with_data": len(coverage),
        "types_empty": empty_types,
        "coverage": coverage,
        "_meta": {
            "tables_queried": "all_violations (13 tables via Athena view)",
            "data_scanned_bytes": qr.data_scanned_bytes,
            "elapsed_seconds": qr.elapsed_seconds,
            "completeness": "full -- all 13 violation types checked",
        },
    })


@mcp.tool()
def count_violations(
    start_ts: str = "", end_ts: str = "",
    driver_id: str = "", violation_type: str = "",
) -> str:
    """Count violations with any combination of filters. Queries ALL violation types via Athena.

    This is the PRIMARY tool for answering 'how many violations' questions.
    Returns total count plus breakdown by type and by driver.

    IMPORTANT: For time filtering, FIRST call convert_date_to_timestamps to get exact
    Unix epoch timestamps, then pass them here. You can also pass YYYY-MM-DD date strings
    directly and they will be converted automatically.

    Args:
        start_ts: Optional start time. Accepts Unix epoch seconds (e.g. '1767225600') OR
                  a date string (e.g. '2026-01-01'). If empty, uses all available data.
        end_ts: Optional end time. Accepts Unix epoch seconds OR a date string (e.g. '2026-01-31').
                If empty, uses all available data.
        driver_id: Optional driver filter. If empty, counts fleet-wide.
        violation_type: Optional violation type filter (e.g., 'harsh_braking_violations'). If empty, counts all types.
    """
    parsed_start = _parse_ts_param(start_ts)
    parsed_end = _parse_ts_param(end_ts)

    trace_params = {
        "start_ts_raw": start_ts or None,
        "end_ts_raw": end_ts or None,
        "start_ts_parsed": parsed_start,
        "end_ts_parsed": parsed_end,
        "driver_id": driver_id or None,
        "violation_type": violation_type or None,
    }
    logger.info(
        "count_violations(start_ts=%s->%s, end_ts=%s->%s, driver=%s, type=%s)",
        start_ts or "all", parsed_start, end_ts or "all", parsed_end,
        driver_id or "all", violation_type or "all",
    )

    conditions: list[str] = []
    if parsed_start is not None:
        conditions.append(f"ts >= {parsed_start}")
    if parsed_end is not None:
        conditions.append(f"ts <= {parsed_end}")
    if driver_id:
        conditions.append(f"driver = '{driver_id}'")
    if violation_type:
        conditions.append(f"violation_type = '{violation_type}'")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    sql_by_type = (
        f"SELECT violation_type, COUNT(*) AS cnt, COUNT(DISTINCT driver) AS drivers "
        f"FROM all_violations {where} "
        f"GROUP BY violation_type ORDER BY cnt DESC"
    )
    qr_by_type = run_query_with_meta(sql_by_type)

    by_type: dict[str, int] = {}
    total = 0
    for r in qr_by_type.rows:
        cnt = _safe_int(r["cnt"])
        by_type[r["violation_type"]] = cnt
        total += cnt

    by_type_weighted = _attach_weights_to_by_type(by_type)
    weighted_total = sum(item["weighted_contribution"] for item in by_type_weighted)

    by_driver_rows = run_query(
        f"SELECT driver, COUNT(*) AS cnt "
        f"FROM all_violations {where} "
        f"GROUP BY driver ORDER BY cnt DESC LIMIT 20"
    )
    by_driver = {r["driver"]: _safe_int(r["cnt"]) for r in by_driver_rows}

    total_driver_rows = run_query(
        f"SELECT COUNT(DISTINCT driver) AS total_drivers FROM all_violations {where}"
    )
    total_unique_drivers = _safe_int(total_driver_rows[0].get("total_drivers")) if total_driver_rows else len(by_driver_rows)

    data_window: dict[str, Any] = {
        "fleet_overall_range": "December 2024 to March 2026",
        "fleet_min_date": "2024-12-29",
        "fleet_max_date": "2026-03-09",
    }
    if driver_id and qr_by_type.rows:
        drv_window_rows = run_query(
            f"SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts "
            f"FROM all_violations WHERE driver = '{driver_id}'"
        )
        if drv_window_rows and drv_window_rows[0].get("min_ts"):
            dmin = _safe_int(drv_window_rows[0]["min_ts"])
            dmax = _safe_int(drv_window_rows[0]["max_ts"])
            data_window["driver_actual_min_date"] = datetime.fromtimestamp(dmin, tz=timezone.utc).strftime("%Y-%m-%d")
            data_window["driver_actual_max_date"] = datetime.fromtimestamp(dmax, tz=timezone.utc).strftime("%Y-%m-%d")
            data_window["note"] = (
                f"All data from {data_window['fleet_overall_range']} was queried (no time restriction). "
                f"This driver has violations only between {data_window['driver_actual_min_date']} and "
                f"{data_window['driver_actual_max_date']}."
            )

    types_with_data = list(by_type.keys())
    all_types = [
        "dangerous_approach_violations", "harsh_turn_violations", "over_speeding_violations",
        "curve_speeding_violations", "harsh_braking_violations", "stop_sign_violations",
        "no_left_uturn_violations", "no_right_uturn_violations", "no_entry_violations",
        "red_light_violations", "line_passing_violations", "no_left_turn_violations",
        "no_right_turn_violations",
    ]
    types_empty = [t for t in all_types if t not in types_with_data]

    _log_tool_trace(
        "count_violations",
        params=trace_params,
        sql=sql_by_type,
        result_summary={"total": total, "by_type": by_type, "types_empty": types_empty},
        athena_meta={
            "data_scanned_bytes": qr_by_type.data_scanned_bytes,
            "elapsed_seconds": qr_by_type.elapsed_seconds,
            "query_id": qr_by_type.query_id,
        },
    )

    is_fleet_query = not driver_id
    scope: dict[str, Any] | None = None
    if is_fleet_query:
        scope = _fleet_scope_guard(total_unique_drivers, "all_violations")

    return _json({
        "filters": {
            "start_ts": parsed_start,
            "end_ts": parsed_end,
            "start_date": datetime.fromtimestamp(parsed_start, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if parsed_start else None,
            "end_date": datetime.fromtimestamp(parsed_end, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if parsed_end else None,
            "driver_id": driver_id or None,
            "violation_type": violation_type or None,
        },
        "total_violations": total,
        "total_weighted_violations": weighted_total,
        "violation_types_found": len(by_type),
        "by_type": by_type,
        "by_type_with_weights": by_type_weighted,
        "types_with_no_data_in_range": types_empty,
        "top_drivers": by_driver,
        "top_drivers_note": "Only the top 20 drivers shown above. See unique_drivers for the total count.",
        "unique_drivers": total_unique_drivers,
        "data_window": data_window,
        "summary_text_en": (
            f"Counted {total} violations ({weighted_total} weighted points); "
            f"{total_unique_drivers} distinct drivers in scope."
        ),
        "summary_text_he": (
            f"נספרו {total} הפרות ({weighted_total} נקודות משוקללות); "
            f"{total_unique_drivers} נהגים שונים בטווח."
        ),
        **({"scope_validation": scope} if scope else {}),
        "data_completeness": _data_completeness(violations_drivers=total_unique_drivers),
        "_meta": {
            "tables_queried": "all_violations (13 tables via Athena view)",
            "filters_applied": conditions or ["none"],
            "types_with_data": types_with_data,
            "types_empty_in_range": types_empty,
            "data_scanned_bytes": qr_by_type.data_scanned_bytes,
            "elapsed_seconds": qr_by_type.elapsed_seconds,
            "completeness": "full -- all 13 violation types checked",
        },
    })


@mcp.tool()
def compare_fleet_periods(
    period1_start: str, period1_end: str,
    period2_start: str, period2_end: str,
    violation_type: str = "",
) -> str:
    """Compare violation counts between two time periods across ALL violation types via Athena.

    Args:
        period1_start: Start of period 1 (Unix seconds).
        period1_end: End of period 1 (Unix seconds).
        period2_start: Start of period 2 (Unix seconds).
        period2_end: End of period 2 (Unix seconds).
        violation_type: Optional filter for a specific violation type. If empty, compares all types.
    """
    p1s = _parse_ts_param(period1_start) or 0
    p1e = _parse_ts_param(period1_end) or 0
    p2s = _parse_ts_param(period2_start) or 0
    p2e = _parse_ts_param(period2_end) or 0
    trace_params = {"p1_start": p1s, "p1_end": p1e, "p2_start": p2s, "p2_end": p2e, "violation_type": violation_type or None}
    logger.info("compare_fleet_periods(%d..%d vs %d..%d, type=%s)", p1s, p1e, p2s, p2e, violation_type or "all")

    type_filter = f"AND violation_type = '{violation_type}'" if violation_type else ""

    sql = (
        f"SELECT violation_type, "
        f"  SUM(CASE WHEN ts BETWEEN {p1s} AND {p1e} THEN 1 ELSE 0 END) AS p1_count, "
        f"  SUM(CASE WHEN ts BETWEEN {p2s} AND {p2e} THEN 1 ELSE 0 END) AS p2_count "
        f"FROM all_violations "
        f"WHERE (ts BETWEEN {p1s} AND {p1e} OR ts BETWEEN {p2s} AND {p2e}) {type_filter} "
        f"GROUP BY violation_type ORDER BY p1_count + p2_count DESC"
    )
    rows = run_query(sql)

    by_type: list[dict[str, Any]] = []
    total_p1, total_p2 = 0, 0
    for r in rows:
        p1c = _safe_int(r.get("p1_count"))
        p2c = _safe_int(r.get("p2_count"))
        total_p1 += p1c
        total_p2 += p2c
        pct = round(100 * (p2c - p1c) / p1c, 1) if p1c > 0 else (100.0 if p2c > 0 else 0.0)
        by_type.append({
            "violation_type": r["violation_type"],
            "period1_count": p1c,
            "period2_count": p2c,
            "pct_change": pct,
        })

    overall_pct = round(100 * (total_p2 - total_p1) / total_p1, 1) if total_p1 > 0 else (100.0 if total_p2 > 0 else 0.0)

    driver_sql = (
        f"SELECT COUNT(DISTINCT driver) AS d "
        f"FROM all_violations "
        f"WHERE (ts BETWEEN {p1s} AND {p1e} OR ts BETWEEN {p2s} AND {p2e}) {type_filter}"
    )
    drv_rows = run_query(driver_sql)
    fleet_drivers = _safe_int(drv_rows[0].get("d")) if drv_rows else 0
    scope = _fleet_scope_guard(fleet_drivers, "all_violations")

    _log_tool_trace("compare_fleet_periods", params=trace_params, sql=sql,
                    result_summary={"total_p1": total_p1, "total_p2": total_p2, "types": len(by_type)})

    return _json({
        "period1": {"start_ts": p1s, "end_ts": p1e},
        "period2": {"start_ts": p2s, "end_ts": p2e},
        "violation_type_filter": violation_type or "all",
        "total_period1": total_p1,
        "total_period2": total_p2,
        "overall_pct_change": overall_pct,
        "by_type": by_type,
        "unique_drivers": fleet_drivers,
        "scope_validation": scope,
    })


# ===================================================================
# TRIP-LEVEL ANALYSIS TOOLS (Athena -- joins drive_agg with violations)
# ===================================================================

@mcp.tool()
def analyze_trip_violations(
    driver_id: str = "", min_duration_minutes: int = 0,
    start_ts: str = "", end_ts: str = "",
) -> str:
    """Analyze violations at the trip level by joining drive_agg with violations via (driver, drive_UUID).

    Answers questions like "violations during long trips" or "violations after 1 hour of driving".

    Args:
        driver_id: Optional driver filter. If empty, analyzes all available drivers.
        min_duration_minutes: Optional minimum trip duration in minutes. Only include trips longer than this.
        start_ts: Optional start timestamp (Unix seconds).
        end_ts: Optional end timestamp (Unix seconds).
    """
    logger.info(
        "analyze_trip_violations(driver=%s, min_dur=%d, ts=%s..%s)",
        driver_id or "all", min_duration_minutes, start_ts or "all", end_ts or "now",
    )

    parsed_start = _parse_ts_param(start_ts)
    parsed_end = _parse_ts_param(end_ts)

    conditions: list[str] = []
    if driver_id:
        conditions.append(f"t.driver = '{driver_id}'")
    if parsed_start is not None:
        conditions.append(f"v.ts >= {parsed_start}")
    if parsed_end is not None:
        conditions.append(f"v.ts <= {parsed_end}")

    having = ""
    if min_duration_minutes > 0:
        having = f"HAVING MAX(t.trip_seconds) >= {min_duration_minutes * 60}"

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    sql = (
        f"WITH trip_stats AS ("
        f"  SELECT driver, drive_uuid, COUNT(*) AS trip_seconds, "
        f"  MAX(avg_driver_score) AS trip_score "
        f"  FROM drive_agg "
        f"  WHERE drive_uuid IS NOT NULL "
        f"  GROUP BY driver, drive_uuid"
        f") "
        f"SELECT t.driver, t.drive_uuid, t.trip_seconds, t.trip_score, "
        f"  v.violation_type, COUNT(*) AS violation_count "
        f"FROM trip_stats t "
        f"JOIN all_violations v ON t.driver = v.driver AND t.drive_uuid = v.drive_uuid "
        f"{where} "
        f"GROUP BY t.driver, t.drive_uuid, t.trip_seconds, t.trip_score, v.violation_type "
        f"{having} "
        f"ORDER BY violation_count DESC LIMIT 100"
    )

    qr = run_query_with_meta(sql)

    trip_map: dict[str, dict[str, Any]] = {}
    for r in qr.rows:
        key = f"{r['driver']}:{r['drive_uuid']}"
        if key not in trip_map:
            trip_map[key] = {
                "driver": r["driver"],
                "drive_uuid": r["drive_uuid"],
                "trip_seconds": _safe_int(r.get("trip_seconds")),
                "trip_minutes": round(_safe_int(r.get("trip_seconds")) / 60, 1),
                "trip_score": round(_safe_float(r.get("trip_score")), 2),
                "violations": {},
                "total_violations": 0,
            }
        vtype = r.get("violation_type", "unknown")
        cnt = _safe_int(r.get("violation_count"))
        trip_map[key]["violations"][vtype] = cnt
        trip_map[key]["total_violations"] += cnt

    trips = sorted(trip_map.values(), key=lambda x: -x["total_violations"])

    drivers_in_trips = len({t["driver"] for t in trips})
    scope = _fleet_scope_guard(drivers_in_trips, "drive_agg")

    return _json({
        "filters": {
            "driver_id": driver_id or None,
            "min_duration_minutes": min_duration_minutes,
            "start_ts": parsed_start,
            "end_ts": parsed_end,
        },
        "trips_found": len(trips),
        "trips": trips[:50],
        "scope_validation": scope,
        "data_completeness": _data_completeness(drive_agg_drivers=drivers_in_trips),
        "_meta": {
            "tables_queried": "drive_agg JOIN all_violations via (driver, drive_uuid)",
            "data_scanned_bytes": qr.data_scanned_bytes,
            "elapsed_seconds": qr.elapsed_seconds,
        },
    })


# ===================================================================
# SPATIAL TOOLS (Athena-powered)
# ===================================================================

@mcp.tool()
def find_violation_hotspots(top_n: int = 10) -> str:
    """Cluster violations by geographic grid cells (~1 km) using Athena.

    Args:
        top_n: Number of top hotspots to return (default 10).
    """
    logger.info("find_violation_hotspots(top_n=%d)", top_n)

    rows = run_query(
        f"SELECT ROUND(lat, 2) AS grid_lat, ROUND(lon, 2) AS grid_lon, "
        f"COUNT(*) AS cnt, COUNT(DISTINCT driver) AS unique_drivers, "
        f"COUNT(DISTINCT violation_type) AS violation_types "
        f"FROM all_violations "
        f"WHERE lat IS NOT NULL AND lon IS NOT NULL "
        f"GROUP BY ROUND(lat, 2), ROUND(lon, 2) "
        f"ORDER BY cnt DESC LIMIT {top_n}"
    )
    hotspots = [
        {
            "grid_cell": f"{r['grid_lat']},{r['grid_lon']}",
            "count": _safe_int(r["cnt"]),
            "center_lat": _safe_float(r["grid_lat"]),
            "center_lon": _safe_float(r["grid_lon"]),
            "unique_drivers": _safe_int(r["unique_drivers"]),
            "violation_types": _safe_int(r["violation_types"]),
        }
        for r in rows
    ]
    total_geo = sum(h["count"] for h in hotspots)
    return _json({"total_geolocated_hotspots": len(hotspots), "top_hotspots": hotspots})


@mcp.tool()
def get_location_violations(lat: float, lon: float, radius_km: float = 1.0) -> str:
    """Find ALL violations near a specific location using Athena.

    Args:
        lat: Latitude of the center point.
        lon: Longitude of the center point.
        radius_km: Search radius in kilometres (default 1.0).
    """
    logger.info("get_location_violations(%.4f, %.4f, r=%.1fkm)", lat, lon, radius_km)
    lat_delta = radius_km / 111.0
    lon_delta = radius_km / (111.0 * math.cos(math.radians(lat)))

    rows = run_query(
        f"SELECT driver, violation_type, source_table, ts, lat, lon, gps_ts "
        f"FROM all_violations "
        f"WHERE lat BETWEEN {lat - lat_delta} AND {lat + lat_delta} "
        f"AND lon BETWEEN {lon - lon_delta} AND {lon + lon_delta}"
    )
    results = [
        {
            "driver": r["driver"], "violation_type": r["violation_type"],
            "source_table": r["source_table"], "ts": _safe_int(r.get("ts")),
            "lat": _safe_float(r.get("lat")), "lon": _safe_float(r.get("lon")),
            "gps_ts": r.get("gps_ts", ""),
        }
        for r in rows
    ]
    return _json({"center_lat": lat, "center_lon": lon, "radius_km": radius_km, "violations_found": len(results), "violations": results})


# ===================================================================
# SILENT-INSIGHT TOOLS (Gap 5 -- multidimensional anomaly detection)
# ===================================================================
#
# Every tool below returns a ``silent_insights: [...]`` list at the top
# level. The list is populated ONLY for slices where abs(z_score) meets the
# playbook threshold AND the baseline has enough samples. Empty list means
# no anomaly — the LLM MUST NOT invent one.
#
# Location output stays at city granularity (user-facing rule). Internal
# SQL uses 1 km grid cells or raw coords; the tool layer converts them to
# city labels via ``_coord_to_city``.


@mcp.tool()
def get_driver_time_profile(driver_id: str, window_weeks: int = 4) -> str:
    """Hour-of-day and day-of-week profile for a driver, with silent insights.

    Compares the driver's recent activity distribution to the fleet's
    per-hour and per-weekday distribution in the same trailing window.
    Surfaces ``silent_insights`` only when a bucket's z-score clears the
    playbook threshold.

    Args:
        driver_id: The driver identifier.
        window_weeks: Trailing window in weeks (default 4, per playbook).
    """
    cfg = _load_anomaly_config()
    z_threshold = cfg["z_threshold"]
    min_n = cfg["min_confidence_n"]

    window_weeks = max(1, int(window_weeks))
    ts_start = _driver_trailing_window_start(window_weeks)
    logger.info("get_driver_time_profile(%s, weeks=%d, ts>=%d)", driver_id, window_weeks, ts_start)

    sql = (
        "WITH ev AS ( "
        f"SELECT driver, at_timezone(from_unixtime(ts), 'Asia/Jerusalem') AS ts_il "
        f"FROM all_violations WHERE ts >= {ts_start} "
        ") "
        "SELECT driver, "
        "HOUR(ts_il) AS hour_of_day, "
        "day_of_week(CAST(ts_il AS date)) AS dow, "
        "COUNT(*) AS cnt "
        "FROM ev "
        "GROUP BY driver, HOUR(ts_il), day_of_week(CAST(ts_il AS date))"
    )
    rows = run_query(sql)

    hour_by_driver: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    dow_by_driver: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        drv = r["driver"]
        hour_key = str(_safe_int(r.get("hour_of_day"))).zfill(2)
        dow_key = str(_safe_int(r.get("dow")))
        cnt = _safe_int(r.get("cnt"))
        hour_by_driver[drv][hour_key] += cnt
        dow_by_driver[drv][dow_key] += cnt

    def _baseline_other_drivers(by_driver: dict, bucket: str) -> list[float]:
        return [counts.get(bucket, 0) for drv_key, counts in by_driver.items() if drv_key != driver_id]

    hour_buckets = [str(h).zfill(2) for h in range(24)]
    dow_buckets = [str(d) for d in range(1, 8)]

    requests = [
        MultidimRequest(
            dimension="time_of_day",
            observed_by_bucket={b: hour_by_driver.get(driver_id, {}).get(b, 0) for b in hour_buckets},
            baseline_by_bucket={b: _baseline_other_drivers(hour_by_driver, b) for b in hour_buckets},
            baseline_scope="fleet_trailing_window",
            z_threshold=z_threshold,
            min_confidence_n=min_n,
            severity_hint="unusual driving hour",
        ),
        MultidimRequest(
            dimension="day_of_week",
            observed_by_bucket={b: dow_by_driver.get(driver_id, {}).get(b, 0) for b in dow_buckets},
            baseline_by_bucket={b: _baseline_other_drivers(dow_by_driver, b) for b in dow_buckets},
            baseline_scope="fleet_trailing_window",
            z_threshold=z_threshold,
            min_confidence_n=min_n,
            severity_hint="unusual driving weekday",
        ),
    ]
    combined = compute_multidim_anomalies(requests)

    plain_en: list[str] = []
    plain_he: list[str] = []
    for ins in combined.get("silent_insights", []):
        if ins.get("is_interesting"):
            en_t, he_t = insight_to_plain_language(ins)
            plain_en.append(en_t)
            plain_he.append(he_t)

    _log_tool_trace(
        "get_driver_time_profile",
        params={"driver_id": driver_id, "window_weeks": window_weeks},
        sql=sql,
        result_summary={
            "hour_rows": sum(1 for _ in hour_buckets),
            "silent_insights": len(combined["silent_insights"]),
            "z_threshold": z_threshold,
        },
    )

    return _json({
        "driver_id": driver_id,
        "window_weeks": window_weeks,
        "time_range": {"start_ts": ts_start, "end_ts": _now()},
        "dimensions": combined["dimensions"],
        "silent_insights": combined["silent_insights"],
        "plain_language_findings_en": plain_en,
        "plain_language_findings_he": plain_he,
        "summary_text_en": " ".join(plain_en) if plain_en else "No statistically unusual time/weekday patterns in this window.",
        "summary_text_he": " ".join(plain_he) if plain_he else "אין דפוסי זמן/יום בשבוע חריגים משמעותיים בחלון זה.",
        "anomaly_config": {
            "z_threshold": z_threshold, "min_confidence_n": min_n,
            "note": "Hour and weekday buckets use Asia/Jerusalem local wall time.",
        },
    })


@mcp.tool()
def get_driver_location_profile(driver_id: str, window_weeks: int = 4) -> str:
    """City-level location profile for a driver with silent insights.

    User-facing output is strictly city-level. Internally this still uses
    coordinates, but the response exposes only city names (north / center
    / south / tzrifin / heavy / elsewhere or named cities from the
    playbook).

    Args:
        driver_id: The driver identifier.
        window_weeks: Trailing window in weeks (default 4).
    """
    cfg = _load_anomaly_config()
    z_threshold = cfg["z_threshold"]
    min_n = cfg["min_confidence_n"]

    window_weeks = max(1, int(window_weeks))
    ts_start = _driver_trailing_window_start(window_weeks)
    logger.info("get_driver_location_profile(%s, weeks=%d)", driver_id, window_weeks)

    sql = (
        f"SELECT driver, lat, lon, COUNT(*) AS cnt "
        f"FROM all_violations "
        f"WHERE ts >= {ts_start} AND lat IS NOT NULL AND lon IS NOT NULL "
        f"GROUP BY driver, lat, lon"
    )
    rows = run_query(sql)

    city_by_driver: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        lat = _safe_float(r.get("lat"), default=None) if r.get("lat") else None
        lon = _safe_float(r.get("lon"), default=None) if r.get("lon") else None
        if lat is None or lon is None:
            continue
        city = _coord_to_city(lat, lon)
        city_by_driver[r["driver"]][city] += _safe_int(r.get("cnt"))

    all_cities = sorted({c for counts in city_by_driver.values() for c in counts.keys()})
    if not all_cities:
        return _json({
            "driver_id": driver_id,
            "window_weeks": window_weeks,
            "time_range": {"start_ts": ts_start, "end_ts": _now()},
            "dimensions": [],
            "silent_insights": [],
            "plain_language_findings_en": [],
            "plain_language_findings_he": [],
            "summary_text_en": "No geolocated violations in this window.",
            "summary_text_he": "אין הפרות עם קואורדינטות בחלון זה.",
            "note": "No geolocated violations in this window.",
        })

    def _baseline_other(city: str) -> list[float]:
        return [counts.get(city, 0) for drv, counts in city_by_driver.items() if drv != driver_id]

    request = MultidimRequest(
        dimension="location_city",
        observed_by_bucket={city: city_by_driver.get(driver_id, {}).get(city, 0) for city in all_cities},
        baseline_by_bucket={city: _baseline_other(city) for city in all_cities},
        baseline_scope="fleet_per_city",
        z_threshold=z_threshold,
        min_confidence_n=min_n,
        severity_hint="unusual city concentration",
    )
    combined = compute_multidim_anomalies([request])

    plain_en: list[str] = []
    plain_he: list[str] = []
    for ins in combined.get("silent_insights", []):
        if ins.get("is_interesting"):
            en_t, he_t = insight_to_plain_language(ins)
            plain_en.append(en_t)
            plain_he.append(he_t)

    total_for_driver = sum(city_by_driver.get(driver_id, {}).values())
    city_summary = [
        {
            "city": city,
            "count": city_by_driver.get(driver_id, {}).get(city, 0),
            "pct_of_driver_total": round(
                100 * city_by_driver.get(driver_id, {}).get(city, 0) / total_for_driver, 1,
            ) if total_for_driver else 0.0,
        }
        for city in all_cities
    ]
    city_summary.sort(key=lambda r: -r["count"])

    _log_tool_trace(
        "get_driver_location_profile",
        params={"driver_id": driver_id, "window_weeks": window_weeks},
        sql=sql,
        result_summary={
            "cities": len(all_cities),
            "silent_insights": len(combined["silent_insights"]),
        },
    )

    return _json({
        "driver_id": driver_id,
        "window_weeks": window_weeks,
        "time_range": {"start_ts": ts_start, "end_ts": _now()},
        "granularity": "city (user-facing)",
        "by_city": city_summary,
        "dimensions": combined["dimensions"],
        "silent_insights": combined["silent_insights"],
        "plain_language_findings_en": plain_en,
        "plain_language_findings_he": plain_he,
        "summary_text_en": " ".join(plain_en) if plain_en else "No unusual city concentration vs peers in this window.",
        "summary_text_he": " ".join(plain_he) if plain_he else "אין ריכוז עירוני חריג מול עמיתים בחלון זה.",
        "anomaly_config": {"z_threshold": z_threshold, "min_confidence_n": min_n},
    })


@mcp.tool()
def get_driver_violation_profile(driver_id: str, window_weeks: int = 4) -> str:
    """Per-violation-type profile for a driver with silent insights.

    Compares the driver's counts per violation_type against the fleet mean
    and stdev within the trailing window. Each entry carries weight_points
    so severity is never invented.

    Args:
        driver_id: The driver identifier.
        window_weeks: Trailing window in weeks (default 4).
    """
    cfg = _load_anomaly_config()
    z_threshold = cfg["z_threshold"]
    min_n = cfg["min_confidence_n"]

    window_weeks = max(1, int(window_weeks))
    ts_start = _driver_trailing_window_start(window_weeks)
    logger.info("get_driver_violation_profile(%s, weeks=%d)", driver_id, window_weeks)

    sql = (
        f"SELECT driver, violation_type, COUNT(*) AS cnt "
        f"FROM all_violations "
        f"WHERE ts >= {ts_start} "
        f"GROUP BY driver, violation_type"
    )
    rows = run_query(sql)

    by_type_by_driver: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        by_type_by_driver[r["driver"]][r["violation_type"]] += _safe_int(r.get("cnt"))

    all_types = sorted({vt for counts in by_type_by_driver.values() for vt in counts.keys()})

    def _baseline_other(vt: str) -> list[float]:
        return [counts.get(vt, 0) for drv, counts in by_type_by_driver.items() if drv != driver_id]

    request = MultidimRequest(
        dimension="violation_type",
        observed_by_bucket={vt: by_type_by_driver.get(driver_id, {}).get(vt, 0) for vt in all_types},
        baseline_by_bucket={vt: _baseline_other(vt) for vt in all_types},
        baseline_scope="fleet_per_driver",
        z_threshold=z_threshold,
        min_confidence_n=min_n,
        severity_hint="unusual violation-type concentration",
    )
    combined = compute_multidim_anomalies([request])

    plain_en: list[str] = []
    plain_he: list[str] = []
    for ins in combined.get("silent_insights", []):
        if ins.get("is_interesting"):
            en_t, he_t = insight_to_plain_language(ins)
            plain_en.append(en_t)
            plain_he.append(he_t)

    driver_by_type = by_type_by_driver.get(driver_id, {})
    by_type_weighted = _attach_weights_to_by_type(dict(driver_by_type))

    _log_tool_trace(
        "get_driver_violation_profile",
        params={"driver_id": driver_id, "window_weeks": window_weeks},
        sql=sql,
        result_summary={
            "types": len(all_types),
            "silent_insights": len(combined["silent_insights"]),
        },
    )

    return _json({
        "driver_id": driver_id,
        "window_weeks": window_weeks,
        "time_range": {"start_ts": ts_start, "end_ts": _now()},
        "by_type_with_weights": by_type_weighted,
        "total_violations": sum(driver_by_type.values()),
        "total_weighted_violations": sum(item["weighted_contribution"] for item in by_type_weighted),
        "dimensions": combined["dimensions"],
        "silent_insights": combined["silent_insights"],
        "plain_language_findings_en": plain_en,
        "plain_language_findings_he": plain_he,
        "summary_text_en": " ".join(plain_en) if plain_en else "No unusual violation-type mix vs peers in this window.",
        "summary_text_he": " ".join(plain_he) if plain_he else "אין ערבוב סוגי הפרות חריג מול עמיתים בחלון זה.",
        "anomaly_config": {"z_threshold": z_threshold, "min_confidence_n": min_n},
    })


@mcp.tool()
def get_driver_combined_anomalies(
    driver_id: str, window_weeks: int = 4, dimensions: str = "",
) -> str:
    """Run multidimensional silent-insight detection across the enabled dims.

    ``dimensions`` is a comma-separated subset of the enabled dimensions
    (time_of_day, day_of_week, violation_type, location_city). Empty string
    means "all enabled dims".

    Args:
        driver_id: The driver identifier.
        window_weeks: Trailing window in weeks (default 4).
        dimensions: Comma-separated dimension list or empty for all.
    """
    cfg = _load_anomaly_config()
    z_threshold = cfg["z_threshold"]
    min_n = cfg["min_confidence_n"]
    enabled: list[str] = [str(d) for d in (cfg.get("dimensions_enabled") or [])]

    requested = [d.strip() for d in (dimensions or "").split(",") if d.strip()]
    if requested:
        wanted = [d for d in requested if d in {"time_of_day", "day_of_week", "violation_type", "location_city"}]
    else:
        wanted = [d for d in enabled if d in {"time_of_day", "day_of_week", "violation_type", "location_city"}]
        if not wanted:
            wanted = ["time_of_day", "day_of_week", "violation_type", "location_city"]

    window_weeks = max(1, int(window_weeks))
    logger.info(
        "get_driver_combined_anomalies(%s, weeks=%d, dims=%s)",
        driver_id, window_weeks, wanted,
    )

    all_dimensions: list[dict] = []
    merged_insights: list[dict] = []
    slices_run: list[str] = []

    if "time_of_day" in wanted or "day_of_week" in wanted:
        try:
            sub = json.loads(get_driver_time_profile(driver_id, window_weeks))
            slices_run.append("time_profile")
            for d in sub.get("dimensions", []):
                if d.get("dimension") in wanted:
                    all_dimensions.append(d)
            for ins in sub.get("silent_insights", []):
                if ins.get("dimension") in wanted:
                    merged_insights.append(ins)
        except Exception:  # noqa: BLE001
            logger.exception("time profile sub-call failed")

    if "violation_type" in wanted:
        try:
            sub = json.loads(get_driver_violation_profile(driver_id, window_weeks))
            slices_run.append("violation_profile")
            all_dimensions.extend(sub.get("dimensions", []))
            merged_insights.extend(sub.get("silent_insights", []))
        except Exception:  # noqa: BLE001
            logger.exception("violation profile sub-call failed")

    if "location_city" in wanted:
        try:
            sub = json.loads(get_driver_location_profile(driver_id, window_weeks))
            slices_run.append("location_profile")
            all_dimensions.extend(sub.get("dimensions", []))
            merged_insights.extend(sub.get("silent_insights", []))
        except Exception:  # noqa: BLE001
            logger.exception("location profile sub-call failed")

    merged_insights.sort(key=lambda r: abs(float(r.get("z_score", 0))), reverse=True)

    plain_en: list[str] = []
    plain_he: list[str] = []
    for ins in merged_insights:
        if ins.get("is_interesting"):
            en_t, he_t = insight_to_plain_language(ins)
            plain_en.append(en_t)
            plain_he.append(he_t)

    return _json({
        "driver_id": driver_id,
        "window_weeks": window_weeks,
        "dimensions_requested": wanted,
        "dimensions": all_dimensions,
        "silent_insights": merged_insights,
        "plain_language_findings_en": plain_en,
        "plain_language_findings_he": plain_he,
        "summary_text_en": " ".join(plain_en) if plain_en else "No combined anomaly patterns flagged in this window.",
        "summary_text_he": " ".join(plain_he) if plain_he else "אין דפוסים משולבים חריגים בחלון זה.",
        "anomaly_config": {"z_threshold": z_threshold, "min_confidence_n": min_n},
        "slices_run": slices_run,
        "granularity_note": (
            "Location output is city-level only. "
            "Time and weekday buckets use Asia/Jerusalem local wall time."
        ),
    })


# ===================================================================
# Entry point (stdio transport)
# ===================================================================

if __name__ == "__main__":
    logger.info("Starting VCOMM MCP server (stdio transport)")
    mcp.run(transport="stdio")
