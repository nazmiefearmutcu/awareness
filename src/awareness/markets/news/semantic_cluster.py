"""Embedding-based story matching (spec v2 §4.6), used together with the lexical v1 rules.

Two items are the same story when their title+lead embeddings are close and they were published within the
cluster window: cosine >= ``STRONG`` on its own, or cosine >= ``WITH_ENTITY`` when both name the same salient
finance entity / country / central bank. Works across languages (multilingual embeddings), which is what lets
a Turkish and an English report of the same event corroborate each other.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

import numpy as np

from awareness.markets.models import NewsItem

STRONG = 0.90
WITH_ENTITY = 0.85
WINDOW = timedelta(hours=36)
_ENTITY_TYPES = frozenset({"equity", "crypto", "fx", "commodity", "index", "central_bank", "country"})


def salient_entities(item: NewsItem) -> set[str]:
    return {e.id.upper() for e in item.entities if e.type in _ENTITY_TYPES and e.salience >= 0.6 and e.confidence >= 0.8}


def best_match(
    item: NewsItem,
    vector: np.ndarray,
    candidates: Sequence[NewsItem],
    candidate_vectors: np.ndarray,
    *,
    strong: float = STRONG,
    with_entity: float = WITH_ENTITY,
    window: timedelta = WINDOW,
) -> tuple[str | None, float]:
    """Story id of the closest qualifying candidate (and its cosine), or ``(None, best_cosine)``."""
    if not candidates or candidate_vectors.size == 0:
        return None, 0.0
    sims = candidate_vectors @ vector
    ents = salient_entities(item)
    best_id: str | None = None
    best_sim = 0.0
    for idx in np.argsort(-sims):
        sim = float(sims[idx])
        if sim < with_entity:
            break
        cand = candidates[int(idx)]
        if cand.id == item.id or cand.story_id is None:
            continue
        if abs(cand.published_at - item.published_at) > window:
            continue
        if sim >= strong or (ents & salient_entities(cand)):
            best_id, best_sim = cand.story_id, sim
            break
    return best_id, best_sim


__all__ = ["STRONG", "WINDOW", "WITH_ENTITY", "best_match", "salient_entities"]
