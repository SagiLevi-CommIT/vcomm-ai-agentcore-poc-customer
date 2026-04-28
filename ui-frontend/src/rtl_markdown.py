"""Markdown to safe HTML for Hebrew RTL bubbles and JSON API result sanitization."""

from __future__ import annotations

import re
from typing import Final

try:
    import bleach  # type: ignore
    _HAS_BLEACH = True
except ImportError:  # pragma: no cover
    bleach = None  # type: ignore
    _HAS_BLEACH = False

import markdown

_DOLLAR_RE = re.compile(r"(?<!\$)\$(?!\$)")

# Semantic tags from python-markdown (sane_lists, nl2br, fenced_code).
_RICH_TAGS: Final[list[str]] = [
    "p",
    "br",
    "ul",
    "ol",
    "li",
    "strong",
    "b",
    "em",
    "i",
    "code",
    "pre",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "hr",
    "a",
    "div",
]

_RICH_ATTRS: Final[dict[str, list[str]]] = {
    "a": ["href", "title", "rel"],
    "code": ["class"],
    "pre": ["class"],
    "ol": ["start"],
    "div": ["dir"],
}

_PROTOCOLS: Final[list[str]] = ["http", "https", "mailto"]

_UNSAFE_TAG_RE = re.compile(
    r"<\s*(script|style|iframe|img|svg|link|meta|object|embed|form|input)\b",
    re.IGNORECASE,
)
_EVENT_HANDLER_RE = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)


def escape_dollars(text: str) -> str:
    """Escape bare $ so downstream markdown/HTML does not trigger LaTeX."""
    return _DOLLAR_RE.sub(r"\\$", text)


def sanitize_rich_html(html: str) -> str:
    """Allow list-like HTML from markdown or model; strip scripts and bad URLs."""
    if not html or not isinstance(html, str):
        return html
    if _HAS_BLEACH:
        return bleach.clean(
            html,
            tags=_RICH_TAGS,
            attributes=_RICH_ATTRS,
            protocols=_PROTOCOLS,
            css_sanitizer=None,
            strip=True,
        )
    cleaned = _UNSAFE_TAG_RE.sub(r"&lt;\1", html)
    return _EVENT_HANDLER_RE.sub(" data-stripped-event=", cleaned)


def markdown_to_safe_html_fragment(md_text: str) -> str:
    """Convert markdown to a bleach-sanitized HTML fragment (no outer RTL wrapper)."""
    if not md_text:
        return ""
    html_out = markdown.markdown(
        md_text,
        extensions=["nl2br", "sane_lists", "fenced_code"],
        output_format="html5",
    )
    return sanitize_rich_html(html_out)


def hebrew_bubble_inner_html(raw: str) -> str:
    """Dollar-escape, then markdown→HTML or rich-sanitize if body already looks like HTML."""
    if not raw:
        return ""
    esc = escape_dollars(raw)
    if esc.lstrip().startswith("<"):
        return sanitize_rich_html(esc)
    return markdown_to_safe_html_fragment(esc)
