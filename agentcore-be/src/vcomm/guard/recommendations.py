"""Recommendations-scope guard (Gap 4).

Server-side safety net that strips out-of-scope recommendations (infrastructure,
weather, procurement, regulatory, external programs) from the final assistant
response before it reaches the client. The LLM is already instructed to stay
in scope via the prompt; this filter is a last-line defense.

Contract:
- ``sanitize_recommendations(text) -> (new_text, was_rewritten, findings)``
- Only the Recommendations / המלצות section is rewritten. Other sections are
  untouched.
- If every bullet in the Recommendations section is blacklisted, the section
  body is replaced with the refusal template. If only some bullets are
  blacklisted, those bullets are removed individually.
- If the Recommendations section ends up empty, the refusal template is used.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger("vcomm.guard.recommendations")

REFUSAL_EN = "No fleet-manager-actionable recommendation at this scope."
REFUSAL_HE = "אין המלצה ברת-פעולה עבור מנהל הצי ברמת הניתוח הנוכחית."

# English patterns — blacklist phrases we never want to see as a recommendation.
BLACKLIST_EN: list[tuple[str, str]] = [
    ("infrastructure_cameras", r"\binstall(?:ing)?\s+(?:more\s+|additional\s+)?(?:speed|traffic|enforcement)?\s*cameras?\b"),
    ("infrastructure_signs", r"\b(?:change|replace|install|add|move|modify|upgrade|repaint|erect)\s+(?:\w+\s+){0,3}signs?\b"),
    ("infrastructure_paint_lines", r"\b(?:paint|repaint|mark|re[- ]?mark)(?:ing)?\s+(?:\w+\s+){0,3}(?:lines?|markings?)\b"),
    ("infrastructure_speed_bumps", r"\b(?:add|install)\s+(?:more\s+)?speed\s+bumps?\b"),
    ("infrastructure_road_design", r"\b(?:redesign|improve)\s+(?:the\s+)?(?:road|junction|intersection|route)\s+(?:design|layout|infrastructure)\b"),
    ("weather_defer", r"\b(?:defer|postpone|cancel)\s+(?:the\s+)?trips?\b"),
    ("weather_monitor", r"\bmonitor\s+(?:the\s+)?weather\s+forecasts?\b"),
    ("weather_reschedule", r"\breschedule\s+(?:driving|trips?)\s+(?:for|due to)\s+weather\b"),
    ("procurement_buy", r"\b(?:buy|purchase|procure|acquire)\s+(?:new\s+|more\s+|additional\s+)?(?:vehicles?|trucks?|fleet\b)"),
    ("procurement_expand", r"\bexpand(?:ing)?\s+(?:the\s+)?fleet\b"),
    ("regulatory_lobby", r"\blobby(?:ing)?\s+(?:for|against)\b"),
    ("regulatory_limits", r"\bchange\s+(?:the\s+)?(?:speed|legal)\s+limits?\b"),
    ("regulatory_policy", r"\bpush(?:ing)?\s+(?:for\s+)?(?:legal|regulatory|policy)\s+changes?\b"),
    ("external_training", r"\benroll(?:ing)?\s+(?:the\s+)?drivers?\s+in\s+(?:external|third[- ]party|outside)\s+(?:training|courses?|programs?)\b"),
]

# Hebrew patterns — same categories, Hebrew phrasing (substring match is enough).
BLACKLIST_HE: list[tuple[str, str]] = [
    ("infrastructure_cameras_he", r"התקנת\s*מצלמות"),
    ("infrastructure_signs_he", r"שינוי\s*שילוט|החלפת\s*שילוט"),
    ("infrastructure_road_design_he", r"תכנון\s*(?:ה)?כביש|עיצוב\s*(?:ה)?כביש"),
    ("weather_defer_he", r"דחיית\s*נסיעות|ביטול\s*נסיעות"),
    ("weather_monitor_he", r"מעקב\s*אחר\s*תחזית"),
    ("procurement_buy_he", r"רכישת\s*רכבים|קניית\s*רכבים"),
    ("regulatory_he", r"שינוי\s*חוק|שינוי\s*תקנה"),
]

SECTION_HEADERS_EN = [
    r"#+\s*\d*\.?\s*\**\s*Recommendations\s*\**\s*[-–—:]*",
    r"\**\s*Recommendations\s*\**\s*[-–—:]",
]
SECTION_HEADERS_HE = [
    r"#+\s*\d*\.?\s*\**\s*המלצות\s*\**\s*[-–—:]*",
    r"\**\s*המלצות\s*\**\s*[-–—:]",
]

# Section break: next ### / ## / numbered bold heading / --- rule / end of text.
NEXT_SECTION_BREAK = re.compile(
    r"(?=\n\s*(?:#+\s+|\d+\.\s*\*\*|\*\*[A-Za-zא-ת][^*]{0,80}\*\*\s*[-–—:]|---+\s*$))",
    re.MULTILINE,
)


@dataclass
class GuardFindings:
    """Summary of what the guard did to a single response."""

    had_recommendations_section: bool = False
    blacklisted_hits: list[dict] = field(default_factory=list)
    section_rewritten: bool = False
    bullets_removed: int = 0


def _compile_patterns() -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for name, pattern in BLACKLIST_EN:
        compiled.append((name, re.compile(pattern, re.IGNORECASE)))
    for name, pattern in BLACKLIST_HE:
        compiled.append((name, re.compile(pattern)))
    return compiled


_COMPILED = _compile_patterns()


def _find_section(text: str, headers: list[str]) -> tuple[int, int] | None:
    """Locate the Recommendations section within ``text``.

    Returns ``(body_start, body_end)`` spanning just the body (text after the
    header line, up to the next section break or end of text). Returns None if
    no header is found.
    """
    for header in headers:
        header_re = re.compile(header, re.MULTILINE)
        m = header_re.search(text)
        if not m:
            continue
        body_start = m.end()
        tail = text[body_start:]
        stop = NEXT_SECTION_BREAK.search(tail)
        body_end = body_start + (stop.start() if stop else len(tail))
        return body_start, body_end
    return None


def _section_hits(body: str) -> list[dict]:
    findings: list[dict] = []
    for name, pattern in _COMPILED:
        for match in pattern.finditer(body):
            findings.append({
                "pattern": name,
                "match": match.group(0).strip(),
                "span": [match.start(), match.end()],
            })
    return findings


def _split_bullets(body: str) -> list[str]:
    """Split a section body into bullet-shaped lines while preserving others."""
    lines = body.splitlines()
    items: list[str] = []
    buffer: list[str] = []

    def _flush() -> None:
        if buffer:
            items.append("\n".join(buffer).rstrip())
            buffer.clear()

    for line in lines:
        stripped = line.lstrip()
        starts_bullet = (
            stripped.startswith("- ")
            or stripped.startswith("* ")
            or stripped.startswith("• ")
            or re.match(r"^\d+[\.\)]\s+", stripped) is not None
        )
        if starts_bullet:
            _flush()
            buffer.append(line)
        else:
            buffer.append(line)
    _flush()
    return items


def _bullet_contains_blacklist(bullet: str) -> list[str]:
    hits: list[str] = []
    for name, pattern in _COMPILED:
        if pattern.search(bullet):
            hits.append(name)
    return hits


def sanitize_recommendations(text: str) -> tuple[str, bool, GuardFindings]:
    """Return ``(sanitized_text, was_rewritten, findings)``.

    Safe on any input string. If ``text`` is empty or has no Recommendations
    section, returns it unchanged with ``was_rewritten=False``.
    """
    findings = GuardFindings()
    if not text or not isinstance(text, str):
        return text, False, findings

    is_hebrew_response = any(
        "\u0590" <= ch <= "\u05FF"
        for ch in text[: min(len(text), 5000)]
    )
    headers = SECTION_HEADERS_HE if is_hebrew_response else SECTION_HEADERS_EN
    refusal = REFUSAL_HE if is_hebrew_response else REFUSAL_EN

    span = _find_section(text, headers)
    if span is None:
        span = _find_section(text, SECTION_HEADERS_HE if headers is SECTION_HEADERS_EN else SECTION_HEADERS_EN)
        if span is None:
            return text, False, findings

    findings.had_recommendations_section = True
    body_start, body_end = span
    body = text[body_start:body_end]

    hits = _section_hits(body)
    findings.blacklisted_hits = hits
    if not hits:
        return text, False, findings

    bullets = _split_bullets(body)
    kept: list[str] = []
    removed = 0
    for bullet in bullets:
        stripped = bullet.strip()
        if not stripped:
            kept.append(bullet)
            continue
        if _bullet_contains_blacklist(bullet):
            removed += 1
            continue
        kept.append(bullet)

    non_blank_kept = [b for b in kept if b.strip()]
    if non_blank_kept:
        new_body = "\n".join(kept).rstrip()
        if not new_body.startswith("\n"):
            new_body = "\n" + new_body
        if not new_body.endswith("\n"):
            new_body = new_body + "\n"
    else:
        new_body = f"\n\n{refusal}\n\n"

    findings.bullets_removed = removed
    findings.section_rewritten = True

    sanitized = text[:body_start] + new_body + text[body_end:]

    logger.warning(
        "recommendations guard: removed=%d blacklist_hits=%d patterns=%s",
        removed,
        len(hits),
        sorted({h["pattern"] for h in hits}),
    )

    return sanitized, True, findings
