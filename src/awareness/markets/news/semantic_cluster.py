"""Embedding-based story matching (spec v2 §4.6), used together with the lexical v1 rules.

An item joins a story when its title+lead embedding is close to one of the story's members AND to the story as a
whole, and they were published within the cluster window:

* member cosine >= ``STRONG`` on its own, or >= ``WITH_ENTITY`` when both name the same salient market entity
  (equity, crypto, FX pair, commodity, index, central bank — not a bare country, which is too broad), and
* cosine to the story centroid (mean of its member vectors) >= ``WITH_ENTITY``, so a story cannot drift by
  chaining (A~B, B~C, C~D) into one cluster of loosely related headlines.

Thresholds were set on multilingual-e5-small against live cross-publisher pairs (2026-11-29): 0.90-0.92 was about
half different events ("TMSF appoints trustee to company X" vs "... company Y"), 0.92+ almost always the same event.
Works across languages, which is what lets a Turkish and an English report of the same event corroborate each other.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import timedelta

import numpy as np

from awareness.markets.models import NewsItem

STRONG = 0.92
WITH_ENTITY = 0.90
WINDOW = timedelta(hours=36)
_ENTITY_TYPES = frozenset({"equity", "crypto", "fx", "commodity", "index", "central_bank"})


def salient_entities(item: NewsItem) -> set[str]:
    return {e.id.upper() for e in item.entities if e.type in _ENTITY_TYPES and e.salience >= 0.6 and e.confidence >= 0.8}


def _unit(v: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(v))
    return v / norm if norm > 0 else v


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
    vec = _unit(np.asarray(vector, dtype=np.float32))
    mat = np.asarray(candidate_vectors, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    mat = np.divide(mat, norms, out=np.zeros_like(mat), where=norms > 0)
    sims = mat @ vec
    members: dict[str, list[int]] = defaultdict(list)
    for idx, cand in enumerate(candidates):
        if cand.story_id is not None:
            members[cand.story_id].append(idx)
    ents = salient_entities(item)
    best_seen = float(sims.max()) if sims.size else 0.0
    checked: set[str] = set()
    for idx in np.argsort(-sims):
        sim = float(sims[idx])
        if sim < with_entity:
            break
        cand = candidates[int(idx)]
        if cand.id == item.id or cand.story_id is None or cand.story_id in checked:
            continue
        if abs(cand.published_at - item.published_at) > window:
            continue
        if not (sim >= strong or (ents & salient_entities(cand))):
            continue
        checked.add(cand.story_id)
        centroid = _unit(mat[members[cand.story_id]].mean(axis=0))
        if float(centroid @ vec) >= with_entity:
            return cand.story_id, sim
    return None, best_seen


__all__ = ["STRONG", "WINDOW", "WITH_ENTITY", "best_match", "salient_entities"]
