"""News quality gate: hard rejects, an explainable 0-100 score, labels and importance.

The gate decides what is visible: default views show only ``premium`` and ``standard``.
Every score component adds a reason string (``"tier2:+38"``, ``"clickbait:-25"``) so the
UI can explain the verdict. Rejected items carry only their reject reasons and score 0.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, cast, get_args
from urllib.parse import SplitResult, urlsplit

import yaml

from awareness.markets.models import (
    ContentType,
    EntityRef,
    NewsItem,
    Publisher,
    QualityLabel,
)

logger = logging.getLogger(__name__)

RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "quality_rules.yaml"

_CONTENT_TYPES: frozenset[str] = frozenset(get_args(ContentType))
_OFFICIAL_KINDS = frozenset({"official", "regulator"})
_SALIENT_FINANCE_TYPES = frozenset({"equity", "crypto", "fx", "commodity", "index", "central_bank"})
RELEVANCE_POINTS = 20  # score points per unit of finance_relevance
LOW_RELEVANCE = 0.45  # below this an item is at most "low" (reason low_relevance_cap)
PREMIUM_RELEVANCE = 0.6  # premium also needs a topic or a salient finance entity
OFFICIAL_FLOOR_RELEVANCE = 0.3  # official/regulator tier-1 items keep "never below standard" from here
SALIENT_CONFIDENCE = 0.8
SALIENT_SALIENCE = 0.6
_TIER_BASE: dict[int, int] = {1: 45, 2: 38, 3: 28, 4: 15, 5: 5}
_IMPORTANCE_TIER_BASE: dict[int, int] = {1: 30, 2: 24, 3: 16, 4: 8, 5: 2}
_TOPIC_WEIGHTS: dict[str, int] = {
    "central_bank": 25,
    "inflation": 20,
    "employment": 20,
    "growth_recession": 15,
    "earnings": 15,
    "guidance": 15,
    "m_and_a": 15,
    "geopolitics": 15,
    "credit_stress": 15,
    "funding_liquidity": 15,
    "sanctions": 12,
    "trade_tariffs": 12,
    "fraud_governance": 12,
    "regulation": 10,
    "energy": 10,
    "litigation": 8,
    "ipo": 8,
    "analyst_rating": 6,
    "management_change": 6,
    "product_launch": 5,
}
_DEFAULT_TOPIC_WEIGHT = 4
# Thresholds chosen on the held-out split (training_report.json): P(offtopic) >= 0.6 is offtopic with precision
# 0.83, >= 0.85 with 0.93; P(promo) needs >= 0.8 for precision >= 0.8 (rules catch most promo already).
LEARNED_REJECT = 0.85  # learned P(offtopic) at/above which a non-official item is rejected
LEARNED_CAP = 0.7  # learned P(offtopic) at/above which an item is at most "low" (round-2 head: precision 0.81)
LEARNED_PROMO_CAP = 0.9  # learned P(opinion_promo + auto_generated) at/above which an item is at most "low" (round-2: precision 0.85)
PREMIUM_LEARNED_MARKET = 0.6  # premium needs learned market relevance at least this high
NON_FINANCE_LEARNED_OVERRIDE = 0.5  # learned market relevance that overrides the keyword non_finance reject
_MAX_CORROBORATION_POINTS = 15
_MAX_CORROBORATION_IMPORTANCE = 20
_FUTURE_TOLERANCE = timedelta(days=1)
_MIDNIGHT = time(0, 0)

TimestampSource = Literal["feed", "article", "fetched"]

_OPINION_PREFIX = re.compile(r"^(opinion|column|commentary|editorial)\s*:")
_ANALYSIS_PREFIX = re.compile(r"^(analysis|explainer)\s*:|^q&a\b")


@dataclass
class QualityVerdict:
    """Outcome of :meth:`QualityGate.evaluate`."""

    score: float
    label: QualityLabel
    reasons: list[str] = field(default_factory=list)
    content_type: ContentType = "news"
    hard_reject: bool = False


@dataclass(frozen=True)
class _Rules:
    clickbait_title: tuple[re.Pattern[str], ...]
    clickbait_summary: tuple[re.Pattern[str], ...]
    roundup_title: tuple[re.Pattern[str], ...]
    mega_caps: frozenset[str]
    key_countries: frozenset[str]
    promo_url: tuple[re.Pattern[str], ...] = ()


def _compile(patterns: Sequence[Any]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(str(p), re.IGNORECASE) for p in patterns)


def load_rules(path: Path) -> _Rules:
    """Parse and compile a quality rules YAML file. Raises on malformed content."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"quality rules {path} must be a mapping")
    clickbait = data.get("clickbait") or {}
    return _Rules(
        clickbait_title=_compile(clickbait.get("title") or []),
        clickbait_summary=_compile(clickbait.get("summary") or []),
        roundup_title=_compile(data.get("roundup") or []),
        mega_caps=frozenset(str(x).upper() for x in data.get("mega_cap_equities") or []),
        key_countries=frozenset(str(x).upper() for x in data.get("key_countries") or []),
        promo_url=_compile(data.get("promo_url") or []),
    )


_QUOTE_FOLD = str.maketrans({chr(0x2019): "'", chr(0x2018): "'", chr(0x201C): '"', chr(0x201D): '"', chr(0x2032): "'"})


def _fold_quotes(text: str | None) -> str:
    """Curly quotes and primes become ASCII so rule patterns written with ' match every publisher."""
    return (text or "").translate(_QUOTE_FOLD)


def _label_for(score: float) -> QualityLabel:
    if score >= 60:
        return "premium"
    if score >= 40:
        return "standard"
    return "low"


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, value))


def _ident(entity: EntityRef) -> str:
    """Normalised entity id: upper-case, without a ``prefix:`` namespace."""
    return entity.id.upper().rsplit(":", 1)[-1]


_CONTENT_BY_KIND: dict[str, ContentType] = {
    "official": "official",
    "regulator": "official",
    "press_release": "press_release",
    "community": "social",
}


def _content_from_title_or_url(item: NewsItem) -> ContentType:
    title = item.title.strip().lower()
    if _OPINION_PREFIX.search(title) or _is_seeking_alpha_article(item):
        return "opinion"
    if _ANALYSIS_PREFIX.search(title):
        return "analysis"
    return "news"


def _split_url(url: str) -> SplitResult | None:
    """Split a URL, or return None when it is malformed (e.g. a broken IPv6 bracket)."""
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _is_seeking_alpha_article(item: NewsItem) -> bool:
    parts = _split_url(item.url)
    if parts is None:
        return False
    host = (parts.hostname or "").lower()
    return host.endswith("seekingalpha.com") and "/article/" in parts.path


def _is_salient_finance(entity: EntityRef) -> bool:
    """A finance entity the story is about: confident, and named in the title or repeatedly."""
    return (
        entity.type in _SALIENT_FINANCE_TYPES
        and entity.confidence >= SALIENT_CONFIDENCE
        and entity.salience >= SALIENT_SALIENCE
    )


def _capped_label(
    score: float, item: NewsItem, finance_relevance: float,
) -> tuple[QualityLabel, list[str]]:
    """Map the score to a label, then apply the relevance caps. Returns (label, cap reasons)."""
    label = _label_for(score)
    if finance_relevance < LOW_RELEVANCE:
        if label != "low":
            return "low", ["low_relevance_cap"]
        return label, []
    if label == "premium" and not (
        finance_relevance >= PREMIUM_RELEVANCE
        and (item.topics or any(_is_salient_finance(e) for e in item.entities))
    ):
        return "standard", ["premium_cap"]
    return label, []


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class QualityGate:
    """Hard-rejects unusable items and scores the rest on a 0-100 scale."""

    def __init__(self, *, max_age_days: int = 7, rules_path: Path | None = None) -> None:
        self._max_age = timedelta(days=max_age_days)
        self._rules = load_rules(rules_path or RULES_PATH)

    # ── content type ────────────────────────────────────────────────────

    def classify_content_type(
        self, item: NewsItem, publisher: Publisher | None, hint: str | None = None
    ) -> ContentType:
        """Resolve the content type: a valid hint wins, then publisher kind, then title/URL."""
        if hint is not None and hint in _CONTENT_TYPES:
            return cast(ContentType, hint)
        kind = publisher.kind if publisher is not None else None
        by_kind = _CONTENT_BY_KIND.get(kind) if kind is not None else None
        if by_kind is not None:
            return by_kind
        return _content_from_title_or_url(item)

    # ── verdict ─────────────────────────────────────────────────────────

    def evaluate(
        self,
        item: NewsItem,
        publisher: Publisher | None,
        *,
        now: datetime,
        finance_relevance: float,
        corroboration: int = 1,
        timestamp_source: Literal["feed", "article", "fetched"] = "feed",
        content_type_hint: str | None = None,
        corroborated_with_substance: bool = False,
        auto_generated: bool = False,
    ) -> QualityVerdict:
        """Gate one enriched item. ``item`` must already carry publisher fields and entities.

        v2 inputs carried on the item: ``substance`` (full | summary | headline), ``relevance`` (learned
        model output, may be empty), ``origin_publisher`` (syndicated origin). ``corroborated_with_substance``
        says another member of the item's story has real substance (a headline-only tier 1-2 item may then be
        shown with that member's summary). ``auto_generated`` comes from the origin detector.
        """
        now_utc = _as_utc(now)
        content_type = self.classify_content_type(item, publisher, content_type_hint)

        rejects = self._hard_rejects(
            item, publisher, now_utc, finance_relevance, timestamp_source, content_type
        )
        learned = item.relevance or {}
        offtopic = float(learned.get("offtopic") or 0.0)
        if not rejects and learned and offtopic >= LEARNED_REJECT and (publisher is None or publisher.kind not in _OFFICIAL_KINDS):
            rejects = [f"learned_offtopic:{offtopic:.2f}"]
        if rejects:
            return QualityVerdict(
                score=0.0, label="rejected", reasons=rejects,
                content_type=content_type, hard_reject=True,
            )

        if publisher is None:  # unreachable: unknown_publisher is a hard reject
            raise ValueError("publisher is required once an item passes the hard rejects")
        components = self._score_components(
            item, publisher, finance_relevance, corroboration, timestamp_source, content_type
        )
        reasons = [name for name, _ in components]
        score = _clamp(sum(delta for _, delta in components))
        label, cap_reasons = _capped_label(score, item, finance_relevance)
        reasons.extend(cap_reasons)
        title_folded = _fold_quotes(item.title)
        summary_folded = _fold_quotes(item.summary)
        if label != "low" and any(
            p.search(title_folded) or p.search(summary_folded) for p in self._rules.roundup_title
        ):
            # Newsletters, podcasts and headline round-ups are not a story of their own.
            label = "low"
            reasons.append("roundup_cap")
        if label != "low" and any(p.search(item.url or "") for p in self._rules.promo_url):
            label = "low"  # paid-advice / sponsored sections (audit news-quality-3)
            reasons.append("promo_url_cap")
        if (
            publisher.kind in _OFFICIAL_KINDS
            and publisher.tier == 1
            and label == "low"
            and finance_relevance >= OFFICIAL_FLOOR_RELEVANCE
        ):
            label = "standard"
            reasons.append("official_floor")
        label = self._tier_cap(label, publisher, item, content_type, reasons)
        label = self._v2_caps(label, item, publisher, corroboration, corroborated_with_substance, auto_generated, reasons)
        return QualityVerdict(
            score=score, label=label, reasons=reasons,
            content_type=content_type, hard_reject=False,
        )

    @staticmethod
    def _v2_caps(  # noqa: PLR0912 - every branch is a separate, explainable rule
        label: QualityLabel,
        item: NewsItem,
        publisher: Publisher,
        corroboration: int,
        corroborated_with_substance: bool,
        auto_generated: bool,
        reasons: list[str],
    ) -> QualityLabel:
        """Substance contract, learned relevance, syndication and link caps (spec v2 §4.1)."""
        order = {"low": 1, "standard": 2, "premium": 3}

        def cap(to: QualityLabel, reason: str) -> None:
            nonlocal label
            if order.get(label, 0) > order[to]:
                label = to
                reasons.append(reason)

        official = publisher.kind in _OFFICIAL_KINDS
        if item.origin_publisher:
            cap("low", f"syndicated:{item.origin_publisher}")
        if auto_generated:
            cap("low", "auto_generated")
        learned = item.relevance or {}
        if learned and not official:
            if float(learned.get("offtopic") or 0.0) >= LEARNED_CAP:
                cap("low", f"learned_offtopic:{float(learned['offtopic']):.2f}")
            if float(learned.get("promo") or 0.0) >= LEARNED_PROMO_CAP:
                cap("low", f"learned_promo:{float(learned['promo']):.2f}")
        substance = item.substance
        if substance == "headline" and not official:
            if publisher.tier <= 2 and corroborated_with_substance:
                cap("standard", "substance:headline_corroborated")
            else:
                cap("low", "substance:headline")
        if label == "premium":
            deep = substance is None or substance == "full" or (substance == "summary" and official and publisher.tier == 1)
            if not deep:  # substance None = item not enriched by the v2 pipeline (legacy rows): no depth rule
                cap("standard", "premium_needs_depth")
            elif learned and float(learned.get("market") or 0.0) < PREMIUM_LEARNED_MARKET and not official:
                cap("standard", f"premium_needs_market_relevance:{float(learned.get('market') or 0.0):.2f}")
            elif publisher.tier > 2 and corroboration < 3 and not official:
                cap("standard", "premium_needs_tier_or_corroboration")
        if item.url.startswith("https://news.google.com/"):
            cap("standard", "unresolved_link")
        return label

    @staticmethod
    def _tier_cap(
        label: QualityLabel, publisher: Publisher, item: NewsItem, content_type: str, reasons: list[str]
    ) -> QualityLabel:
        """Default views show tier 1-3 newsrooms only.

        Tier 4 (aggregators, promo-prone platforms, PR wires) is capped at ``low`` — except a press
        release whose issuer is a salient entity of the item (a primary source), capped at
        ``standard``. Tier 5 (community/social) is always ``low``. Users can still opt into
        low-quality items through the quality floor.
        """
        if publisher.tier >= 5 and label in ("premium", "standard"):
            reasons.append("tier5_cap")
            return "low"
        if publisher.tier == 4 and label in ("premium", "standard"):
            primary_release = content_type == "press_release" and any(
                e.type == "equity" and e.salience >= 1.0 for e in item.entities
            )
            if primary_release:
                if label == "premium":
                    reasons.append("tier4_release_cap")
                    return "standard"
                return label
            reasons.append("tier4_cap")
            return "low"
        return label

    # ── hard rejects ────────────────────────────────────────────────────

    def _hard_rejects(
        self,
        item: NewsItem,
        publisher: Publisher | None,
        now: datetime,
        finance_relevance: float,
        timestamp_source: TimestampSource,
        content_type: ContentType,
    ) -> list[str]:
        reasons: list[str] = []
        if publisher is None:
            reasons.append("unknown_publisher")
        parts = _split_url(item.url)
        if parts is None or parts.scheme not in {"http", "https"} or not parts.netloc:
            reasons.append("missing_url")
        title = item.title.strip()
        if not title:
            reasons.append("missing_title")
        if timestamp_source == "fetched":
            reasons.append("missing_timestamp")
        published = item.published_at  # validated as UTC by NewsItem
        if published < now - self._max_age:
            reasons.append("stale")
        if published > now + _FUTURE_TOLERANCE:
            reasons.append("future_timestamp")
        if len(title) < 20:
            reasons.append("title_too_short")
        kind = publisher.kind if publisher is not None else None
        learned_market = float((item.relevance or {}).get("market") or 0.0)
        if (
            finance_relevance < 0.25
            and kind not in _OFFICIAL_KINDS
            and item.content_type != "social"
            and learned_market < NON_FINANCE_LEARNED_OVERRIDE  # keyword recall gaps (SAP job cuts) are not rejected
        ):
            reasons.append("non_finance")
        if kind == "community" and finance_relevance < 0.5:
            reasons.append("community_low_signal")
        return reasons

    # ── score components ────────────────────────────────────────────────

    def _score_components(
        self,
        item: NewsItem,
        publisher: Publisher,
        finance_relevance: float,
        corroboration: int,
        timestamp_source: TimestampSource,
        content_type: ContentType,
    ) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        base = _TIER_BASE[publisher.tier]
        out.append((f"tier{publisher.tier}:+{base}", base))
        relevance_pts = round(RELEVANCE_POINTS * max(0.0, min(1.0, finance_relevance)))
        out.append((f"relevance:+{relevance_pts}", relevance_pts))

        summary = (item.summary or "").strip()
        out.extend(self._depth(item, summary))

        if item.author and item.author.strip():
            out.append(("author:+5", 5))
        if timestamp_source in {"feed", "article"} and item.published_at.time() != _MIDNIGHT:
            out.append(("time_precise:+3", 3))

        if any(_is_salient_finance(e) for e in item.entities):
            out.append(("entity_high_conf:+7", 7))
        if item.topics:
            out.append(("topic:+5", 5))

        extra = max(0, corroboration - 1)
        corro_pts = min(_MAX_CORROBORATION_POINTS, 5 * extra)
        if corro_pts > 0:
            out.append((f"corroboration:+{corro_pts}", corro_pts))

        out.extend(self._penalties(item, publisher, summary, content_type))
        return out

    @staticmethod
    def _depth(item: NewsItem, summary: str) -> list[tuple[str, float]]:
        if item.word_count >= 300:
            return [("depth_body300:+20", 20)]
        if item.word_count >= 120:
            return [("depth_body120:+12", 12)]
        if len(summary) >= 140:
            return [("depth_summary140:+8", 8)]
        if len(summary) >= 60:
            return [("depth_summary60:+4", 4)]
        return []

    def _penalties(
        self, item: NewsItem, publisher: Publisher, summary: str, content_type: ContentType
    ) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        title = item.title.strip()
        title_folded = _fold_quotes(title)
        clickbait = any(p.search(title_folded) for p in self._rules.clickbait_title) or any(
            p.search(_fold_quotes(summary)) for p in self._rules.clickbait_summary
        )
        if clickbait:
            out.append(("clickbait:-25", -25))

        letters = [c for c in title if c.isalpha()]
        if len(letters) >= 12 and sum(c.isupper() for c in letters) / len(letters) >= 0.7:
            out.append(("all_caps_title:-10", -10))

        if content_type == "opinion":
            out.append(("opinion:-5", -5))

        has_issuer_anchor = any(
            e.type == "equity" and e.salience == 1.0 for e in item.entities
        )
        if (publisher.kind == "press_release" or content_type == "press_release") and not has_issuer_anchor:
            out.append(("press_release:-10", -10))

        if publisher.paywalled and not summary:
            out.append(("paywalled_no_summary:-10", -10))

        if title.endswith("?") and not item.entities:
            out.append(("question_no_entity:-5", -5))

        if item.summary is not None and (summary == title or len(summary) < 25):
            out.append(("boilerplate_summary:-3", -3))
        return out


def _topic_weight(topic: str) -> int:
    return _TOPIC_WEIGHTS.get(topic.lower(), _DEFAULT_TOPIC_WEIGHT)


def compute_importance(item: NewsItem, *, corroboration: int = 1) -> float:
    """Deterministic 0-100 importance of a gated item.

    Preconditions for the pipeline: ``evaluate`` has set ``quality_label`` (``rejected`` yields
    0 and ``low`` is scaled by 0.6), and ``content_type`` holds the verdict's content type
    (``official`` earns +15). Both fields default to values that silently change the score.
    """
    if item.quality_label == "rejected":
        return 0.0
    rules = _default_rules()

    score = float(_IMPORTANCE_TIER_BASE.get(item.publisher_tier, 2))
    if item.content_type == "official":
        score += 15
    weights = sorted((_topic_weight(t) for t in item.topics), reverse=True)[:2]
    score += sum(weights)
    if any(_is_salient_anchor(e, rules) for e in item.entities):
        score += 10
    extra = max(0, corroboration - 1)
    score += min(_MAX_CORROBORATION_IMPORTANCE, 5 * extra)

    score = _clamp(score)
    if item.quality_label == "low":
        score *= 0.6
    return score


def _is_salient_anchor(entity: EntityRef, rules: _Rules) -> bool:
    if entity.salience != 1.0:
        return False
    if entity.type in {"index", "central_bank"}:
        return True
    if entity.type == "country":
        return _ident(entity) in rules.key_countries
    if entity.type == "equity":
        return _ident(entity) in rules.mega_caps
    return False


@lru_cache(maxsize=1)
def _default_rules() -> _Rules:
    """Packaged rules, loaded once. Importance always uses the packaged rules."""
    return load_rules(RULES_PATH)


__all__ = ["RULES_PATH", "QualityGate", "QualityVerdict", "compute_importance", "load_rules"]
