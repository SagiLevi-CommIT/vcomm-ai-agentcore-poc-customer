"""Strip analyst / data-science jargon from user-facing assistant text."""

from __future__ import annotations

import re

# Phrases and tokens fleet managers should not see unless they asked.
_JARGON_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("z_score", re.compile(r"\bz[-_ ]?scores?\b", re.IGNORECASE)),
    ("z_score_he", re.compile(r"ציון\s*ז")),
    ("baseline_mean", re.compile(r"\bbaseline[_\s-]?means?\b", re.IGNORECASE)),
    ("baseline_stdev", re.compile(r"\bbaseline[_\s-]?stdevs?\b", re.IGNORECASE)),
    ("confidence_n", re.compile(r"\bconfidence[_\s-]?ns?\b", re.IGNORECASE)),
    ("stdev", re.compile(r"\bstd\.?\s*devs?\.?\b|\bstdevs?\b", re.IGNORECASE)),
    ("sigma", re.compile(r"\bσ\b")),
    ("percentile", re.compile(r"\bpercentiles?\b", re.IGNORECASE)),
    ("sigma_word", re.compile(r"\bsigma\b", re.IGNORECASE)),
]


def strip_analyst_jargon(text: str) -> str:
    """Remove or neutralize analyst jargon from the full assistant message.

    Safe on empty / non-string input. Idempotent for repeated runs.
    """
    if not text or not isinstance(text, str):
        return text

    out = text
    for _name, pat in _JARGON_PATTERNS:
        out = pat.sub("", out)

    # Collapse excessive whitespace left after removals
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out
