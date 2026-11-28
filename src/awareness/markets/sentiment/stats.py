"""Small, dependency-free statistics for sentiment components (v2): percentile, robust z, freshness."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta

MAD_SCALE = 1.4826  # makes the median absolute deviation consistent with a normal stdev


def percentile_rank(value: float, history: Sequence[float]) -> float | None:
    """Share (0-100) of ``history`` at or below ``value``; None with fewer than 20 observations."""
    clean = [h for h in history if h is not None and math.isfinite(h)]
    if len(clean) < 20 or not math.isfinite(value):
        return None
    below = sum(1 for h in clean if h < value)
    equal = sum(1 for h in clean if h == value)
    return round(100.0 * (below + 0.5 * equal) / len(clean), 1)


def robust_z(value: float, history: Sequence[float]) -> float | None:
    """(value - median) / (1.4826·MAD) over ``history``; None with fewer than 20 points or zero spread."""
    clean = sorted(h for h in history if h is not None and math.isfinite(h))
    if len(clean) < 20 or not math.isfinite(value):
        return None
    median = _median(clean)
    mad = _median(sorted(abs(h - median) for h in clean)) * MAD_SCALE
    if mad <= 1e-12:
        return None
    return round((value - median) / mad, 2)


def mean(values: Sequence[float]) -> float | None:
    clean = [v for v in values if v is not None and math.isfinite(v)]
    return sum(clean) / len(clean) if clean else None


def is_fresh(as_of: datetime | None, now: datetime, max_age: timedelta) -> bool:
    return as_of is not None and now - as_of <= max_age


def clip(value: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def _median(sorted_values: Sequence[float]) -> float:
    n = len(sorted_values)
    mid = n // 2
    return sorted_values[mid] if n % 2 else (sorted_values[mid - 1] + sorted_values[mid]) / 2


__all__ = ["clip", "is_fresh", "mean", "percentile_rank", "robust_z"]
