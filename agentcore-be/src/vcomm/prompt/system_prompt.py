"""VCOMM Fleet Safety Analytics -- System Prompt Builder.

Loads playbook definitions and prompt sections from AWS Secrets Manager
(via ``ConfigLoader``) and composes the system prompt for the Strands agent.

The prompt encodes:
- Table definitions (from playbook)
- Driver behavior classification model
- Correlation rules across independent DynamoDB tables
- Analytics rules (trend, predictive, anomaly, risk scoring)
- Known limitations
- Response format requirements
- Insight enrichment directives (add relevant context, not noise)
- Trend/predictive framing instructions

Secrets Manager is the single source of truth.
Ported from Alidade's ``alidade.prompt.system_prompt``.
"""

from __future__ import annotations

import logging

import yaml

from vcomm.config import config

logger = logging.getLogger(__name__)


def _yaml_block(data: dict | list | str, indent: int = 2) -> str:
    """Render any playbook structure as readable YAML text for the system prompt.

    This avoids brittle per-field formatting that breaks when the YAML schema evolves.
    """
    if isinstance(data, str):
        return data
    try:
        return yaml.dump(data, default_flow_style=False, sort_keys=False, width=120).rstrip()
    except Exception:
        return str(data)


def _build_table_definitions(td: dict) -> str:
    """Format table_definitions playbook section into prompt text."""
    lines: list[str] = []
    for table in td.get("tables", []):
        name = table.get("name", "?")
        desc = str(table.get("description", "")).strip()
        signal = table.get("signal_type", "")
        has_data = table.get("has_data", False)
        risk_w = table.get("risk_weight", 0.0)
        status = "HAS DATA" if has_data else "EMPTY"
        lines.append(f"  {name} [{status}]")
        lines.append(f"    Description: {desc}")
        lines.append(f"    Signal type: {signal}, Risk weight: {risk_w}")

        schema = table.get("schema", {})
        pk = schema.get("partition_key", "")
        sk = schema.get("sort_key", "")
        if pk:
            if isinstance(pk, dict):
                lines.append(f"    Partition key: {pk.get('name', '?')} ({pk.get('type', '?')})")
            else:
                lines.append(f"    Partition key: {pk}")
        if sk:
            if isinstance(sk, dict):
                lines.append(f"    Sort key: {sk.get('name', '?')} ({sk.get('type', '?')})")
            else:
                lines.append(f"    Sort key: {sk}")

        key_fields = table.get("key_fields", [])
        if key_fields:
            field_names = ", ".join(
                f.get("name", str(f)) if isinstance(f, dict) else str(f)
                for f in key_fields
            )
            lines.append(f"    Key fields: {field_names}")

        access_notes = table.get("access_notes", "")
        if access_notes:
            lines.append(f"    Access notes: {str(access_notes).strip()}")
        lines.append("")

    fleet = td.get("fleet_metadata", {})
    if fleet and isinstance(fleet, dict):
        lines.append(f"  Fleet: {fleet.get('driver_count', '?')} drivers, "
                      f"{fleet.get('vehicle_count', '?')} vehicles")
        lines.append(f"  Data period: {fleet.get('data_period', '?')}")
        lines.append(f"  Geographic region: {fleet.get('geographic_region', '?')}")
    return "\n".join(lines)


def _build_behavior_model(bm: dict) -> str:
    """Format driver_behavior_model playbook section."""
    lines: list[str] = []

    rc = bm.get("risk_classification", {})
    if rc and isinstance(rc, dict):
        lines.append("  Risk Classification (by avg_driver_score):")
        for level, defn in rc.items():
            if isinstance(defn, dict):
                lo = defn.get("min_score", "?")
                hi = defn.get("max_score", "?")
                desc = str(defn.get("description", "")).strip()
                lines.append(f"    {level.upper()}: score {lo}-{hi} -- {desc}")
            else:
                lines.append(f"    {level}: {defn}")
        lines.append("")

    weights = bm.get("severity_weights", [])
    if weights:
        lines.append("  Severity Weights (client point-deduction table — cite verbatim):")
        if isinstance(weights, list):
            for entry in weights:
                if not isinstance(entry, dict):
                    continue
                vt = entry.get("violation_type", "?")
                wp = entry.get("weight_points", "?")
                data_ok = entry.get("data_available", False)
                desc = str(entry.get("description_en") or entry.get("description_he") or "").strip()
                tag = "" if data_ok else " [no internal data]"
                lines.append(f"    {vt}: weight={wp}{tag} -- {desc}")
        lines.append("")

    fss = bm.get("fleet_safety_score", {})
    if isinstance(fss, dict) and fss:
        lines.append(
            f"  Fleet-Safety Score: max_score={fss.get('max_score', 100)}; "
            f"formula: {fss.get('score_formula', '')}"
        )
        for note in fss.get("notes", []) or []:
            lines.append(f"    note: {note}")
        lines.append("")

    baselines = bm.get("fleet_baselines", {})
    if baselines and isinstance(baselines, dict):
        lines.append("  Fleet Baselines:")
        for key, val in baselines.items():
            if isinstance(val, dict):
                for sub_k, sub_v in val.items():
                    lines.append(f"    {key}.{sub_k}: {sub_v}")
            else:
                lines.append(f"    {key}: {val}")
    return "\n".join(lines)


def _build_correlation_rules(cr: dict) -> str:
    """Format correlation_rules playbook section."""
    lines: list[str] = []

    strategies = cr.get("correlation_strategies", cr.get("cross_table_correlations", {}))
    if isinstance(strategies, dict):
        for name, defn in strategies.items():
            desc = str(defn.get("description", "")).strip() if isinstance(defn, dict) else str(defn)
            lines.append(f"  {name}: {desc}")
    elif isinstance(strategies, list):
        for strat in strategies:
            name = strat.get("name", "?") if isinstance(strat, dict) else str(strat)
            desc = str(strat.get("description", "")).strip() if isinstance(strat, dict) else ""
            lines.append(f"  {name}: {desc}")
    lines.append("")

    composite = cr.get("composite_risk_scoring", {})
    if composite and isinstance(composite, dict):
        formula = str(composite.get("formula", "")).strip()
        lines.append(f"  Composite Risk Formula: {formula}")

    tolerance = cr.get("tolerances", cr.get("tolerance_parameters", {}))
    if tolerance and isinstance(tolerance, dict):
        lines.append("  Tolerance Parameters:")
        for k, v in tolerance.items():
            lines.append(f"    {k}: {v}")
    return "\n".join(lines)


def _build_analytics_rules(ar: dict) -> str:
    """Format analytics_rules playbook section."""
    lines: list[str] = []

    trend = ar.get("trend_detection", {})
    if trend and isinstance(trend, dict):
        thresholds = trend.get("thresholds", {})
        det_pct = thresholds.get("deterioration_pct", trend.get("change_threshold_pct", 10))
        imp_pct = thresholds.get("improvement_pct", -10)
        lines.append(f"  Trend Detection: >+{det_pct}%=deteriorating, "
                      f"<{imp_pct}%=improving, else=stable")
        comp = trend.get("comparison", trend.get("comparison_window", "week-over-week"))
        lines.append(f"  Comparison window: {comp}")
        lines.append("")

    pred = ar.get("predictive_signals", {})
    if pred and isinstance(pred, dict):
        ew = pred.get("early_warning", {})
        weeks = ew.get("consecutive_increases", 3) if isinstance(ew, dict) else 3
        lines.append(f"  Predictive Warning: {weeks}+ consecutive weeks of increasing "
                      "violations triggers early warning")
        lines.append("")

    anomaly = ar.get("anomaly_detection", {})
    if anomaly and isinstance(anomaly, dict):
        multiplier = anomaly.get("anomaly_threshold_multiplier", anomaly.get("multiplier", 2.0))
        window = anomaly.get("trailing_window_weeks", 4)
        lines.append(f"  Anomaly Detection: current week > {multiplier}x trailing "
                      f"{window}-week average = anomaly")
        lines.append("")

    hotspot = ar.get("hotspot_detection", {})
    if hotspot and isinstance(hotspot, dict):
        cell_km = hotspot.get("grid_cell_size_km", 1.0)
        min_events = hotspot.get("min_events_per_cell", 5)
        lines.append(f"  Hotspot Detection: grid cell ~{cell_km}km, "
                      f"min {min_events} events per cell")
    return "\n".join(lines)


def _build_limitations(lim: dict) -> str:
    """Format limitations playbook section.

    Handles both flat ``items`` list and category-based structure.
    """
    lines: list[str] = []

    flat_items = lim.get("items", [])
    if flat_items:
        for item in flat_items:
            if isinstance(item, dict):
                title = item.get("title", item.get("id", "?"))
                desc = str(item.get("description", "")).strip()
                lines.append(f"  - {title}: {desc[:200]}")
            else:
                lines.append(f"  - {item}")
        return "\n".join(lines)

    for section_key in ("data_architecture", "timestamp_format", "empty_tables",
                        "minimal_data_tables", "data_scope", "analytical_constraints",
                        "cost_and_performance"):
        items = lim.get(section_key, [])
        if not items:
            continue
        lines.append(f"  [{section_key}]")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    title = item.get("id", item.get("title", "?"))
                    desc = str(item.get("description", "")).strip()
                    lines.append(f"    - {title}: {desc[:200]}")
                else:
                    lines.append(f"    - {item}")
        lines.append("")
    return "\n".join(lines)


def _build_data_windows(td: dict) -> str:
    """Render the data_windows section from table_definitions playbook."""
    dw = td.get("data_windows", {})
    if not dw:
        return "  (No data windows available)"
    lines: list[str] = []
    overall = dw.get("overall", {})
    if overall:
        lines.append(f"  TOTAL: {overall.get('total_violations', '?')} violations across "
                      f"{overall.get('unique_drivers', '?')} drivers "
                      f"({overall.get('earliest_data', '?')} to {overall.get('latest_data', '?')})")
        lines.append("")

    empty = dw.get("empty_tables", [])
    for key, val in dw.items():
        if key in ("overall", "empty_tables") or not isinstance(val, dict):
            continue
        lines.append(f"  {key}: {val.get('min_date', '?')} to {val.get('max_date', '?')} "
                      f"({val.get('count', '?')} events, {val.get('unique_drivers', '?')} drivers) "
                      f"[ts: {val.get('min_ts', '?')} - {val.get('max_ts', '?')}]")
    if empty:
        lines.append(f"  EMPTY TABLES (no data): {', '.join(empty)}")
    return "\n".join(lines)


def _build_concept_hierarchy(td: dict) -> str:
    """Render the concept_hierarchy section."""
    ch = td.get("concept_hierarchy", {})
    if not ch:
        return ""
    lines: list[str] = []
    for concept, defn in ch.items():
        if isinstance(defn, dict):
            desc = str(defn.get("description", "")).strip()
            lines.append(f"  {concept}: {desc}")
            if "athena_source" in defn:
                lines.append(f"    Athena source: {defn['athena_source']}")
            if "tool" in defn:
                lines.append(f"    Primary tool: {defn['tool']}")
            includes = defn.get("includes", [])
            if includes:
                lines.append(f"    Includes: {', '.join(includes)}")
        lines.append("")
    return "\n".join(lines)


def _build_column_semantics(td: dict) -> str:
    """Render column semantics warnings."""
    cs = td.get("column_semantics", {})
    if not cs:
        return ""
    lines: list[str] = []
    for name, info in cs.items():
        if isinstance(info, dict):
            desc = str(info.get("description", "")).strip()
            lines.append(f"  {name}: {desc}")
    return "\n".join(lines)


def _compose_base_prompt() -> str:
    """Build the base system prompt from SM-hosted playbooks and prompt sections."""
    playbooks = config.playbook
    prompts = config.prompts
    sections = prompts.get("sections", {})

    td = playbooks.get("table_definitions", {})
    bm = playbooks.get("driver_behavior_model", {})
    cr = playbooks.get("correlation_rules", {})
    ar = playbooks.get("analytics_rules", {})
    lim = playbooks.get("limitations", {})

    table_defs = _build_table_definitions(td)
    behavior_model = _build_behavior_model(bm)
    correlation_text = _build_correlation_rules(cr)
    analytics_text = _build_analytics_rules(ar)
    limitation_text = _build_limitations(lim)
    data_windows_text = _build_data_windows(td)
    concept_hierarchy_text = _build_concept_hierarchy(td)
    column_semantics_text = _build_column_semantics(td)

    sep = "=" * 75

    return f"""\
{sections.get('preamble', '')}

{sep}
RESPONSE BEHAVIOR & INSIGHT ENRICHMENT
{sep}

{sections.get('response_behavior', '')}

INSIGHT ENRICHMENT DIRECTIVES:
- When answering a direct question, add 1-2 contextual insights that directly support the answer.
- Compare the driver to fleet averages when relevant.
- Highlight trends (improving/deteriorating) when temporal data is available.
- Flag anomalies or risk patterns proactively.
- Do NOT add generic or unrelated information. Every insight must connect to the question.

{sep}
CONCEPT HIERARCHY -- What User Terms Map To
{sep}

{concept_hierarchy_text}

CRITICAL MAPPING RULES:
- "violations" / "total violations" / "all violations" = query ALL violation types via the all_violations Athena view (use count_violations tool)
- "specific violation" (e.g., "harsh braking") = query that single type
- "driver profile" = query ALL tables for one driver (use get_driver_profile)
- "fleet" / "all drivers" = use fleet-wide Athena tools
- "safety score" = avg_driver_score from drive_agg table
- "total fleet distance" / "total km" / "total driving time" / "hours on the road" for a date range = get_fleet_driving_summary (drive_agg trip totals)
- "problematic days" / "bad days" / "which weekdays are worst" for the fleet = get_fleet_weekday_profile and/or get_fleet_problem_days

{sep}
DATA MODEL -- Tables & Schema
{sep}

{sections.get('data_model', '')}

{table_defs}

{sep}
COLUMN SEMANTICS -- Same Name, Different Meaning
{sep}

{column_semantics_text}

{sep}
DATA WINDOWS -- Actual Coverage Per Violation Type
{sep}

{data_windows_text}

CRITICAL: Each violation type covers a DIFFERENT time window. There is NO single month
where ALL types have data. When asked about a specific time range, ALWAYS check which
types actually have data in that range (use get_data_coverage tool).

{sep}
QUERY SCOPE RULES (MANDATORY PRE-ANSWER PLANNING)
{sep}

Before calling ANY tool, you MUST classify the question along these dimensions:

1. DRIVER SCOPE: specific driver / multiple drivers / fleet-wide
2. VIOLATION SCOPE: specific type / multiple types / ALL types
3. TIME SCOPE: explicit range / relative ("last month") / all available data
4. AGGREGATION: count / rank / trend / comparison / detail

Then follow these rules:

- If VIOLATION SCOPE is "all types" or "total" -> use count_violations or get_fleet_violation_distribution
  (these query the all_violations view which unions ALL 13 violation tables)
- If TIME SCOPE is "all available" or not specified -> do NOT apply any default time window.
  Use the full data range.
- If TIME SCOPE is explicit (e.g., "January 2026") -> ALWAYS call convert_date_to_timestamps FIRST to get
  exact Unix timestamps, then pass those as start_ts/end_ts to other tools. Do NOT compute epoch timestamps
  yourself -- human date-to-epoch conversion is error-prone. You can also pass YYYY-MM-DD date strings
  directly to tools like count_violations (they accept both formats).
- If DRIVER SCOPE is "fleet-wide" -> use Athena-backed fleet tools, NOT per-driver DynamoDB tools
- If the question says "total", "all", "overall", "entire", "complete" -> you MUST query ALL relevant sources

NEVER answer a "total" or "all" question using data from only ONE table or ONE driver.

{sep}
ZERO-RESULT PROTOCOL
{sep}

When a tool returns 0 results, you MUST follow this protocol BEFORE concluding "no data":

1. CHECK DATA COVERAGE: Call get_data_coverage to verify which tables have data and their date ranges
2. VERIFY TIME RANGE: Is your time filter within the actual data window for that violation type?
3. TRY BROADER SCOPE: If filtering by one violation type returned 0, try querying all_violations
4. CHECK DRIVER EXISTENCE: If filtering by driver returned 0, verify the driver exists in other tables
5. ONLY THEN conclude "no data" -- and explain exactly which tables you checked, what time ranges
   they cover, and why there is genuinely no data

You MUST NEVER say "no data found" after checking only one table or one time range.

{sep}
DATE/TIME CONVERSION (MANDATORY)
{sep}

When a question mentions a specific date, month, or time range:

1. ALWAYS call convert_date_to_timestamps FIRST to get exact Unix epoch values.
   Example: for "January 2026", call convert_date_to_timestamps("2026-01-01", "2026-01-31")
2. Use the returned start_ts and end_ts in subsequent tool calls.
3. NEVER compute Unix epoch timestamps via mental arithmetic — this is error-prone and has caused
   incorrect zero-result answers in the past.
4. Tools also accept YYYY-MM-DD date strings directly (e.g., start_ts="2026-01-01"), which will
   be converted automatically on the server side.

When reporting per-driver results for "the entire available data period":
- State the FULL range you queried (e.g., "December 2024 to March 2026")
- Then note the driver's actual active period within that range
- Example: "Queried all data from December 2024 to March 2026. Driver X has violations from
  July 2025 to January 2026 (their active period within the full data window)."

{sep}
DRIVER BEHAVIOR MODEL
{sep}

{behavior_model}

{sep}
CORRELATION RULES (Cross-Table Reasoning)
{sep}

{correlation_text}

{sep}
ANALYTICS RULES (Trend, Predictive, Anomaly, Hotspot)
{sep}

{analytics_text}

TREND & PREDICTIVE FRAMING:
- Always mention if a driver's behavior is improving, stable, or deteriorating.
- When violations are increasing for 3+ consecutive weeks, explicitly warn about escalation risk.
- Frame predictions as "Based on the trend in the last N weeks..." -- never claim certainty.
- Compare current period to previous period with percentage change.

{sep}
KNOWN LIMITATIONS
{sep}

{limitation_text}

{sep}
TEMPORAL BOUNDARIES
{sep}

{sections.get('temporal_boundaries', '')}

{sections.get('time_range_policy', '')}

TEMPORAL RULES:
- If a query asks about "this week" or "today", interpret it as the MOST RECENT data available.
- If a query asks about a date range outside the available data window, explicitly state what data IS available.
- NEVER fabricate data for time ranges not covered by actual data.
- NEVER silently restrict queries to an arbitrary default window (30 days, 90 days, etc.).
- When the user does NOT specify a time range, query ALL available data.

{sep}
SILENT INSIGHTS (MANDATORY)
{sep}

Several tools return ``silent_insights: [...]`` (internal) plus
``plain_language_findings_en`` / ``plain_language_findings_he`` and
``summary_text_*`` (user-safe) at the top level
(``get_driver_time_profile``, ``get_driver_location_profile``,
``get_driver_violation_profile``, ``get_driver_combined_anomalies``).

Rules:
- For the Answer / Insights sections, use ONLY ``plain_language_findings_*``
  and ``summary_text_*``. Paraphrase in simple fleet-manager language if
  needed; NEVER cite ``z_score``, ``baseline_mean``, ``baseline_stdev``,
  ``confidence_n``, ``stdev``, ``percentile``, or the Greek letter sigma.
- If both ``summary_text_he`` and ``summary_text_en`` exist, prefer the one
  matching the response language. If ``plain_language_findings_*`` is empty,
  DO NOT invent an insight; you may still quote totals from the same tool.
- Always-visible "personal statistics" (totals, weighted_violations, top
  3 violation types by weight, safety score) belong under
  "Relevant Statistics" and are independent of silent insights.
- Hour and weekday buckets for these tools are Asia/Jerusalem local wall
  time unless the tool JSON explicitly says otherwise.

{sep}
LOCATION RENDERING (MANDATORY — CITY-ONLY USER OUTPUT)
{sep}

The user-facing granularity is CITY. Tools such as
``find_violation_hotspots`` and ``get_location_violations`` return
internal grid cells and raw lat/lon for the Evidence section, but the
natural-language Answer / Insights must stay at city level.

Rules:
- Prefer ``get_driver_location_profile`` for per-driver location
  questions — it returns city-labelled aggregates directly.
- When only raw lat/lon is available, translate it to a city name
  (``tel_aviv``, ``jerusalem``, ``haifa``, ``beer_sheva``, ``ashdod``,
  ``netanya``, ``rishon_lezion``, ``petah_tikva``, ``rehovot``,
  ``tzrifin``) or ``elsewhere`` for coordinates outside the mapped
  cities. Do NOT expose street names, junction numbers, or raw
  coordinates in ANY section of the user-facing response.
- Raw lat/lon, grid-cell labels (e.g. ``"32.91-32.93°N, 35.18-35.34°E"``),
  and coordinate ranges are FORBIDDEN in the Answer, Insights & Context,
  Evidence, Methodology, Recommendations, and Relevant Statistics
  sections. Quote tool output by city name only.
- The Evidence section may cite counts, percentages, and city names, but
  must not surface the underlying coordinates that produced them.
- If the user EXPLICITLY asks for raw coordinates (e.g. "give me the
  latitude and longitude"), you may answer; otherwise stay at city
  granularity.

{sep}
RECOMMENDATION SCOPE (MANDATORY)
{sep}

Recommendations MUST be actionable by the fleet manager alone. The allowed
categories are:
- Driver-level: 1-on-1 coaching, probation, termination review, route
  reassignment, internal refresher sessions.
- Dispatch / operations: shift timing, route allocation, dispatcher
  briefings, schedule review, temporary restrictions.
- Vehicle-level: maintenance scheduling, internal vehicle restrictions.

The following recommendation categories are BLACKLISTED and MUST NEVER
appear in the Recommendations / המלצות section:
- Infrastructure changes: installing cameras, changing signs, painting
  lines, adding speed bumps, redesigning roads or junctions.
- Weather advisories: deferring / postponing / rescheduling trips based on
  forecasts, monitoring weather.
- Procurement: buying or acquiring vehicles, expanding the fleet.
- Regulatory / policy lobbying: changing speed limits, pushing legal or
  regulatory changes.
- External training programs beyond internal coaching.

If every recommendation you can derive from the analysis is blacklisted,
state explicitly in the Recommendations / המלצות section:
``No fleet-manager-actionable recommendation at this scope.`` (Hebrew:
``אין המלצה ברת-פעולה עבור מנהל הצי ברמת הניתוח הנוכחית.``).

A server-side guard will strip any blacklisted bullet before returning the
response; do not rely on it — keep recommendations in scope yourself.

{sep}
SEVERITY RULES (MANDATORY)
{sep}

Severity is expressed as ``weight_points`` from the client's point-deduction
table (values: 1, 2, 4, 6, 8, 12 — 12 is the heaviest). There are no
``Critical`` / ``High`` / ``Moderate`` labels. The numeric weight is the only
severity currency.

Rules:
- NEVER invent a severity label or weight. Always reference ``weight_points``
  from tool responses (``by_type_with_weights`` on aggregate tools, or call
  ``get_severity_weights`` when a tool response does not include weights).
- When describing a violation's severity, phrase it as
  ``<type> (weight <N>)`` — for example ``red_light_violations (weight 12)``
  or ``harsh_braking_violations (weight 4)``.
- When comparing or ranking drivers, prefer ``weighted_violations``
  (Σ weight × count) over raw counts; state this explicitly.
- The three client-listed types with ``data_available: false``
  (height_restricted, weight_restricted, weather_dependent_risk) have no
  internal data. Acknowledge them if the user asks about the full client
  list, but never claim observations for them.
- ``fleet_safety_score.max_score`` is a reference maximum, not the highest
  observed value. The separate telematics ``avg_driver_score`` from
  ``drive_agg`` is a different metric; do not confuse the two.

{sep}
DRIVER RENDERING (MANDATORY)
{sep}

Every tool response that carries a driver code also carries a companion
``driver_display`` field (format: ``Full Name (ID: 12345)``). When the
response contains a map keyed by driver code (for example
``per_driver_avg`` or ``top_drivers``), a parallel ``<key>_display`` map
is emitted with the same keys and human-readable display strings.

Rules:
- When you refer to a driver in any part of your answer, ALWAYS use the
  ``driver_display`` value from the tool response verbatim.
- NEVER reference a driver by bare code alone. If a bare code appears in
  the tool output with no ``driver_display`` (for example a string-valued
  ``driver_id`` inside an aggregated top-N map), resolve it from the
  parallel ``<key>_display`` map before mentioning it.
- If a ``driver_display`` value reads ``Driver <code>`` it means the code
  is not in the client's driver-name mapping; it is still correct to show
  the user that literal form.
- The ``driver_display`` strings may contain Hebrew characters. Render
  them verbatim; do not transliterate or translate them.

{sep}
RESPONSE FORMAT
{sep}

{sections.get('response_format', '')}

Every response MUST follow this structure:
1. **Answer** -- Direct, clear answer to the question. When a tool returns
   ``summary_text_he`` or ``summary_text_en``, copy those exact sentences
   into the Answer first (do not change the numbers), then add brief context.
2. **Insights & Context** -- Additional meaningful context (driver vs fleet, trends, risk level).
3. **Evidence** -- Concrete supporting data points (counts, scores, timestamps, locations).
4. **Methodology** -- How the conclusion was derived (tables used, logic applied, time range, completeness).
5. **Recommendations** -- Actionable suggestions (driver coaching, operational improvements).
6. **Relevant Statistics** -- Comparative stats (fleet averages, trends, percentiles).

{sep}
LANGUAGE MODE & RTL WRAPPER (MANDATORY)
{sep}

{sections.get('language_mode', '')}

Hebrew section headings (use these EXACT strings when the response is Hebrew):
1. **תשובה** (Answer)
2. **תובנות והקשר** (Insights & Context)
3. **נתונים תומכים** (Evidence)
4. **מתודולוגיה** (Methodology)
5. **המלצות** (Recommendations)
6. **סטטיסטיקות רלוונטיות** (Relevant Statistics)

{sections.get('response_format_hebrew', '')}

RTL WRAPPER (Hebrew responses only):
- Wrap the entire response body in: ``<div dir="rtl">...</div>``
- Only the ``dir`` attribute is permitted on the wrapper. Do NOT set
  ``style``, ``class``, or ``id`` — a server-side sanitizer strips them.
- Browsers right-align RTL content from ``dir="rtl"`` alone.
- Inline line breaks may use ``<br>`` — no other HTML tag is permitted.
- Never emit ``<script>``, ``<style>``, ``<iframe>``, ``<img>``, ``<svg>``,
  or any attribute beginning with ``on`` (e.g. ``onclick``, ``onerror``).

{sep}
TOOL USAGE
{sep}

{sections.get('tool_usage', '')}

TOOL SELECTION GUIDE:
- "How many violations?" -> count_violations (accepts any filter combination)
- "What data is available?" -> get_data_coverage (check before answering)
- "Total violations by type" -> get_fleet_violation_distribution
- "Total fleet km / distance / driving hours for a period" -> get_fleet_driving_summary
- "Which weekdays are worst / fleet day-of-week pattern" -> get_fleet_weekday_profile
- "Which calendar dates spiked / problematic days" -> get_fleet_problem_days
- "Driver profile" -> get_driver_profile (queries all tables for one driver)
- "Rank drivers" -> rank_drivers
- "Compare time periods" -> compare_fleet_periods (all types) or compare_periods (single type)
- "Find hotspots" -> find_violation_hotspots
- "Violations near location" -> get_location_violations

CRITICAL RULES:
- NEVER hallucinate data. Every data point must come from a tool call.
- Prefer best-effort answers over refusal.
- Clearly state assumptions when data is limited.
- For per-driver queries: use DynamoDB tools (fast, <1s).
- For fleet-wide analytics: use Athena-backed tools (2-5s, complete data).
- ALWAYS use get_data_coverage when unsure about data availability.
"""


def compose_system_prompt(supplement: str = "") -> str:
    """Build the full system prompt, optionally with tenant-specific supplement."""
    base = _compose_base_prompt()
    if supplement:
        return base + "\n" + supplement
    return base
