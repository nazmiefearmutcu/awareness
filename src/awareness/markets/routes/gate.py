"""``GET /quality/gate`` — what the news quality gate did in a window.

Counts items by quality label and summarises why items were held back (``low``) or ``rejected``: the reason key is
the part before ``:`` of each non-score reason (``learned_offtopic:0.91`` → ``learned_offtopic``,
``duplicate_of:<id>`` → ``duplicate_of``). Score components (``tier2:+38``, ``relevance:+19``) are not reasons.
Window by publication time, like ``/news``.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta
from typing import Any

from fastapi import Query

_SCORE_RE = re.compile(r"^[a-z0-9_]+:[+-]\d+(?:\.\d+)?$")
LABELS = ("premium", "standard", "low", "rejected")


def reason_keys(reasons: list[str]) -> list[str]:
    """Distinct non-score reason keys, in order."""
    keys: list[str] = []
    for reason in reasons:
        if _SCORE_RE.match(reason):
            continue
        key = reason.split(":", 1)[0]
        if key and key not in keys:
            keys.append(key)
    return keys


def gate_summary(items: list[Any]) -> dict[str, Any]:
    by_label = Counter(i.quality_label for i in items)
    reasons: Counter[str] = Counter()
    for item in items:
        if item.quality_label in ("low", "rejected"):
            reasons.update(reason_keys(item.quality_reasons))
    return {
        "total": len(items),
        "by_label": {label: by_label.get(label, 0) for label in LABELS},
        "reasons": [{"key": key, "count": count} for key, count in reasons.most_common()],
    }


def register(router: Any, api: Any) -> None:
    @router.get("/quality/gate")
    def quality_gate(hours: float = Query(default=24, gt=0, le=24 * 7)) -> dict[str, Any]:
        store = api.get_store()
        items = store.recent_news(api.now() - timedelta(hours=hours), min_quality="rejected", limit=50_000)
        data = {"window_hours": hours, **gate_summary(items)}
        notes = [] if items else ["no news items in the window"]
        return api.envelope(data, notes=notes)


__all__ = ["gate_summary", "reason_keys", "register"]
