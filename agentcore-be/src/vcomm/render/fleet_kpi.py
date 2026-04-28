"""Plain-language summaries for fleet KPI tools (no LLM involvement)."""

from __future__ import annotations

import math
from typing import Any


def format_duration_hms(total_seconds: int) -> str:
    """Human-readable duration (hours minutes seconds)."""
    sec = max(0, int(total_seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


def format_duration_summary(
    total_seconds: int,
    *,
    locale: str = "en",
) -> str:
    """One-line summary for Answer section."""
    hms = format_duration_hms(total_seconds)
    if locale == "he":
        return f"זמן נהיגה כולל בצי: {hms}."
    return f"Total fleet driving time: {hms}."


def format_distance_summary(
    total_km: float,
    *,
    locale: str = "en",
) -> str:
    """One-line distance summary (comma-separated thousands)."""
    rounded = round(float(total_km), 1)
    s = f"{rounded:,.1f}".rstrip("0").rstrip(".")
    if locale == "he":
        return f"מרחק כולל בצי: {s} ק״מ."
    return f"Total fleet distance: {s} km."


def insight_to_plain_language(ins: dict[str, Any]) -> tuple[str, str]:
    """Turn a silent_insights row into plain EN/HE text (no z-score jargon)."""
    dim = str(ins.get("dimension", ""))
    bucket = str(ins.get("bucket", ""))
    observed = ins.get("observed")
    hint = str(ins.get("severity_hint", "")).strip()

    if dim == "day_of_week":
        en = f"Activity in this bucket ({bucket}) is higher than typical for this driver compared to peers."
        he = f"פעילות ביום/חלון {bucket} גבוהה מהרגיל עבור הנהג בהשוואה לעמיתים."
    elif dim == "time_of_day":
        en = f"Activity in hour bucket {bucket} is unusual for this driver relative to peers."
        he = f"פעילות בשעה {bucket} חריגה יחסית לנהג זה בהשוואה לעמיתים."
    elif dim == "location_city":
        en = f"Concentration of events in {bucket} stands out for this driver."
        he = f"ריכוז אירועים באזור {bucket} בולט עבור הנהג."
    elif dim == "violation_type":
        en = f"Violation type {bucket} is unusually frequent for this driver."
        he = f"סוג ההפרה {bucket} בולט בתדירות יחסית לנהג זה."
    else:
        en = f"Notable pattern in {dim} (bucket {bucket})."
        he = f"דפוס בולט ב-{dim} (חלון {bucket})."

    if hint:
        en = f"{en} ({hint})"
        he = f"{he} ({hint})"
    if observed is not None:
        en = f"{en} Observed count: {observed}."
        he = f"{he} מספר אירועים: {observed}."
    return en, he


def format_problem_day_narrative_he(
    date_iso: str,
    weighted_total: int,
    pct_above_avg: float,
) -> str:
    """Short Hebrew narrative for a single problematic calendar day."""
    pct = int(round(pct_above_avg)) if not math.isnan(pct_above_avg) else 0
    if pct > 0:
        extra = f", כ-{pct}% מעל ממוצע התקופה"
    else:
        extra = ", מעל ממוצע התקופה"
    return (
        f"ביום {date_iso} נרשמה פעילות גבוהה מהממוצע "
        f"({weighted_total} נקודות משוקללות{extra})."
    )
