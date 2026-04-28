"""Multidimensional anomaly scoring (Gap 5).

Pure-Python helpers that compute z-scores for a single driver slice against
an appropriate peer baseline and return a compact ``silent_insights`` shape
for the MCP tool layer to surface.

Design goals:
- Pure functions, no AWS / Athena / DynamoDB calls inside this module.
- Config (z_threshold, min_confidence_n) is read from the playbook once;
  call-sites pass the resolved values in.
- The ``is_interesting`` contract is strict: only slices where
  ``abs(z_score) >= z_threshold`` AND ``confidence_n >= min_confidence_n``
  are marked interesting. Everything else is returned with
  ``is_interesting=false`` so the LLM can still see the raw distribution
  but must not surface it as an insight.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Iterable


@dataclass
class AnomalyResult:
    """Single-slice anomaly score."""

    dimension: str
    bucket: str
    observed: float
    baseline_mean: float
    baseline_stdev: float
    z_score: float
    confidence_n: int
    is_interesting: bool
    severity_hint: str = ""
    baseline_scope: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class MultidimRequest:
    """Explicit inputs for a multidim anomaly computation."""

    dimension: str
    observed_by_bucket: dict[str, float]
    baseline_by_bucket: dict[str, Iterable[float]]
    baseline_scope: str = ""
    z_threshold: float = 2.0
    min_confidence_n: int = 5
    severity_hint: str = ""

    def __post_init__(self) -> None:
        self.observed_by_bucket = {str(k): float(v) for k, v in self.observed_by_bucket.items()}


@dataclass
class DimensionReport:
    """Per-dimension breakdown + silent insights only (already filtered)."""

    dimension: str
    buckets: list[dict] = field(default_factory=list)
    silent_insights: list[dict] = field(default_factory=list)


def _mean_std(samples: Iterable[float]) -> tuple[float, float, int]:
    values = [float(v) for v in samples if v is not None]
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0, n
    variance = sum((v - mean) ** 2 for v in values) / (n - 1)
    stdev = math.sqrt(variance)
    return mean, stdev, n


def compute_slice_anomaly(
    observed: float,
    baseline_values: Iterable[float],
    *,
    dimension: str,
    bucket: str,
    z_threshold: float = 2.0,
    min_confidence_n: int = 5,
    baseline_scope: str = "",
    severity_hint: str = "",
) -> AnomalyResult:
    """Return the ``AnomalyResult`` for a single slice.

    ``observed`` is the value for the current slice (e.g. this driver's
    count in a bucket); ``baseline_values`` is the peer distribution the
    slice is compared against. Deterministic when the inputs are fixed.
    """
    mean, stdev, n = _mean_std(baseline_values)
    if stdev > 0 and n >= 2:
        z = (float(observed) - mean) / stdev
    else:
        z = 0.0
    is_interesting = (
        n >= min_confidence_n
        and stdev > 0
        and abs(z) >= z_threshold
    )
    return AnomalyResult(
        dimension=dimension,
        bucket=str(bucket),
        observed=float(observed),
        baseline_mean=round(mean, 4),
        baseline_stdev=round(stdev, 4),
        z_score=round(z, 3),
        confidence_n=int(n),
        is_interesting=bool(is_interesting),
        severity_hint=severity_hint,
        baseline_scope=baseline_scope,
    )


def compute_dimension_report(request: MultidimRequest) -> DimensionReport:
    """Compute every bucket for a single dimension and filter silent insights.

    Returns the full bucket list (for transparency / always-on stats) plus
    a ``silent_insights`` list containing ONLY the buckets with
    ``is_interesting=true``.
    """
    buckets: list[dict] = []
    insights: list[dict] = []
    for bucket, observed in request.observed_by_bucket.items():
        peer = request.baseline_by_bucket.get(bucket, [])
        result = compute_slice_anomaly(
            observed=observed,
            baseline_values=peer,
            dimension=request.dimension,
            bucket=bucket,
            z_threshold=request.z_threshold,
            min_confidence_n=request.min_confidence_n,
            baseline_scope=request.baseline_scope,
            severity_hint=request.severity_hint,
        )
        buckets.append(result.to_dict())
        if result.is_interesting:
            insights.append(result.to_dict())
    return DimensionReport(
        dimension=request.dimension,
        buckets=buckets,
        silent_insights=insights,
    )


def compute_multidim_anomalies(
    requests: Iterable[MultidimRequest],
) -> dict:
    """Run a sequence of ``MultidimRequest`` and merge the silent insights.

    Output shape::

        {
          "dimensions": [
            {"dimension": ..., "buckets": [...]},  # always-on distribution
            ...
          ],
          "silent_insights": [...],  # only is_interesting=true
        }
    """
    all_dimensions: list[dict] = []
    merged_insights: list[dict] = []
    for req in requests:
        report = compute_dimension_report(req)
        all_dimensions.append({
            "dimension": report.dimension,
            "baseline_scope": req.baseline_scope,
            "buckets": report.buckets,
        })
        merged_insights.extend(report.silent_insights)
    merged_insights.sort(key=lambda r: abs(float(r.get("z_score", 0))), reverse=True)
    return {
        "dimensions": all_dimensions,
        "silent_insights": merged_insights,
    }
