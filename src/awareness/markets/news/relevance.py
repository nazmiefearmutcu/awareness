"""Learned relevance and multilingual sentiment for news items (spec v2 §4.4, §4.5).

One sentence embedding per item (``title. summary`` with the e5 ``query:`` prefix — the same text the heads
were trained on) feeds two small softmax heads shipped in ``data/models``:

* ``relevance_head``: market_moving | company | markets_analysis | opinion_promo | offtopic | auto_generated
  → ``relevance = {class, market, promo, offtopic, probs, model}`` where market = P(market_moving) +
  P(company) + P(markets_analysis) and promo = P(opinion_promo) + P(auto_generated).
* ``sentiment_head``: positive | negative | neutral → a :class:`SentimentScore` (score = P(pos) - P(neg)).

If the embedder or a head cannot load, :attr:`LearnedModels.available` is False with the reason in
:attr:`LearnedModels.error`; callers fall back to the v1 rules and report it (never silently).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from awareness.markets.config import PACKAGE_DATA_DIR
from awareness.markets.errtext import short_error
from awareness.markets.models import NewsItem, SentimentScore

log = logging.getLogger(__name__)

MODELS_DIR = PACKAGE_DATA_DIR / "models"
SUMMARY_CHARS = 280
MARKET_CLASSES = ("market_moving", "company", "markets_analysis")
PROMO_CLASSES = ("opinion_promo", "auto_generated")


def embed_text(title: str, summary: str | None) -> str:
    """The exact text the heads were trained on."""
    title = (title or "").strip()
    summary = (summary or "").strip()
    return f"{title}. {summary[:SUMMARY_CHARS]}" if summary else title


def item_text(item: NewsItem) -> str:
    return embed_text(item.title, item.summary or item.excerpt)


class LearnedModels:
    """Lazily loaded embedder + heads; thread-safe; one instance per process (see :func:`get_models`)."""

    def __init__(self, embed_model: str, models_dir: Path = MODELS_DIR) -> None:
        self.embed_model = embed_model
        self.models_dir = Path(models_dir)
        self._lock = threading.Lock()
        self._loaded = False
        self.embedder: Any = None
        self.relevance_head: Any = None
        self.sentiment_head: Any = None
        self.error: str | None = None

    @property
    def available(self) -> bool:
        self.load()
        return self.error is None and self.embedder is not None and self.relevance_head is not None

    @property
    def model_tag(self) -> str:
        return f"aw-learned:{self.embed_model.rsplit('/', 1)[-1]}:v1"

    @property
    def status(self) -> dict[str, Any]:
        """Load state for /health and /status. Never calls :meth:`load`: a status read must not
        download the embedder, so ``not_loaded`` is reported as-is until something else loads it."""
        if not self._loaded:
            state = "not_loaded"
        elif self.error is None and self.embedder is not None and self.relevance_head is not None:
            state = "ready"
        else:
            state = "unavailable"
        return {
            "state": state,
            "model": self.model_tag,
            "embed_model": self.embed_model,
            "error": self.error,
        }

    def load(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            try:
                from awareness.markets.ml.embed import Embedder
                from awareness.markets.ml.heads import SoftmaxHead

                rel_path = self.models_dir / "relevance_head"
                if not rel_path.with_suffix(".npz").exists():
                    raise FileNotFoundError(f"missing {rel_path}.npz")
                self.relevance_head = SoftmaxHead.load(rel_path)
                sent_path = self.models_dir / "sentiment_head"
                if sent_path.with_suffix(".npz").exists():
                    self.sentiment_head = SoftmaxHead.load(sent_path)
                if self.relevance_head.meta.embed_model != self.embed_model:
                    raise ValueError(
                        f"relevance head was trained on {self.relevance_head.meta.embed_model}, not {self.embed_model}"
                    )
                embedder = Embedder(self.embed_model)
                embedder.load()
                self.embedder = embedder
            except Exception as exc:  # reported through health / pipeline stats, never silent
                self.error = short_error(exc)
                log.error("learned news models unavailable: %s", self.error)
            finally:
                self._loaded = True

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        if not self.available:
            raise RuntimeError(self.error or "learned models unavailable")
        return self.embedder.embed(list(texts), kind="query")

    def relevance(self, vectors: np.ndarray) -> list[dict[str, Any]]:
        head = self.relevance_head
        probs = head.predict_proba(vectors)
        classes = list(head.meta.classes)
        out = []
        for row in probs:
            p = {c: float(v) for c, v in zip(classes, row, strict=True)}
            best = max(p, key=p.__getitem__)
            out.append({
                "class": best,
                "market": round(sum(p.get(c, 0.0) for c in MARKET_CLASSES), 4),
                "promo": round(sum(p.get(c, 0.0) for c in PROMO_CLASSES), 4),
                "offtopic": round(p.get("offtopic", 0.0), 4),
                "probs": {c: round(v, 4) for c, v in p.items()},
                "model": self.model_tag,
            })
        return out

    def sentiment(self, vectors: np.ndarray) -> list[SentimentScore] | None:
        head = self.sentiment_head
        if head is None:
            return None
        classes = list(head.meta.classes)
        out = []
        for row in head.predict_proba(vectors):
            p = {c: float(v) for c, v in zip(classes, row, strict=True)}
            label = max(p, key=p.__getitem__)
            score = max(-1.0, min(1.0, p.get("positive", 0.0) - p.get("negative", 0.0)))
            out.append(SentimentScore(label=label, score=round(score, 4), confidence=round(p[label], 4),  # type: ignore[arg-type]
                                      model=f"{self.model_tag}:sentiment"))
        return out


_INSTANCES: dict[str, LearnedModels] = {}
_INSTANCES_LOCK = threading.Lock()


def get_models(embed_model: str) -> LearnedModels:
    with _INSTANCES_LOCK:
        if embed_model not in _INSTANCES:
            _INSTANCES[embed_model] = LearnedModels(embed_model)
        return _INSTANCES[embed_model]


__all__ = ["LearnedModels", "embed_text", "get_models", "item_text"]
