"""VCOMM Orchestrator -- question classifier.

Classifies user questions into categories:
  - **answerable**: Can be answered using the fleet safety tools
  - **out_of_scope**: Completely outside fleet safety analysis domain

Out-of-scope patterns and the refusal template are loaded from Secrets
Manager (``vcomm/app-config`` and ``vcomm/prompts``).

Ported from Alidade's ``alidade.orchestration.orchestrator``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum

from vcomm.config import config

logger = logging.getLogger(__name__)


class QuestionCategory(Enum):
    ANSWERABLE = "answerable"
    OUT_OF_SCOPE = "out_of_scope"


def _load_patterns() -> list[tuple[re.Pattern[str], str]]:
    """Compile out-of-scope regex patterns from Secrets Manager config."""
    raw = config.app_config.get("out_of_scope_patterns", [])
    patterns: list[tuple[re.Pattern[str], str]] = []
    for entry in raw:
        patterns.append((
            re.compile(entry["pattern"], re.IGNORECASE),
            entry["reason"],
        ))
    return patterns


@dataclass(frozen=True)
class ClassificationResult:
    category: QuestionCategory
    question: str
    reason: str | None = None
    refusal_message: str | None = None


def classify(question: str) -> ClassificationResult:
    """Classify a user question."""
    if not question or not question.strip():
        return ClassificationResult(
            category=QuestionCategory.OUT_OF_SCOPE,
            question=question,
            reason="empty question",
            refusal_message="Please provide a question about fleet safety or driver behavior.",
        )

    refusal_template = config.prompts.get("refusal_template", "")
    patterns = _load_patterns()

    for pattern, reason in patterns:
        if pattern.search(question):
            logger.info(
                "Question classified as out_of_scope (reason=%s): %.80s",
                reason,
                question,
            )
            return ClassificationResult(
                category=QuestionCategory.OUT_OF_SCOPE,
                question=question,
                reason=reason,
                refusal_message=refusal_template.format(reason=reason),
            )

    logger.info("Question classified as answerable: %.80s", question)
    return ClassificationResult(
        category=QuestionCategory.ANSWERABLE,
        question=question,
    )


def classify_question(question: str) -> tuple[str, str]:
    """Convenience wrapper returning (category, payload) tuple.

    Returns ``("answerable", question)`` or ``("out_of_scope", refusal_message)``.
    """
    result = classify(question)
    if result.category is QuestionCategory.ANSWERABLE:
        return ("answerable", result.question)
    return ("out_of_scope", result.refusal_message or "")
