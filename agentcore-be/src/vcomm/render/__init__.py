"""Server-side formatting for fleet KPI tool responses (render, don't compute)."""

from vcomm.render.fleet_kpi import (
    format_distance_summary,
    format_duration_hms,
    format_duration_summary,
    format_problem_day_narrative_he,
    insight_to_plain_language,
)

__all__ = [
    "format_distance_summary",
    "format_duration_hms",
    "format_duration_summary",
    "format_problem_day_narrative_he",
    "insight_to_plain_language",
]
