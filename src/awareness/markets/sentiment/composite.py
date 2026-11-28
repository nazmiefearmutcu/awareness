"""Composite market regime and crypto positioning indices (spec v2 §7.1, §7.2).

Each component is read from stored indicator points, compared with its own history (1-year percentile and
252-observation robust z), and sign-aligned so that 0 = extreme fear and 100 = extreme greed. Only FRESH
components count; the response lists every component with ``used`` and the reason when it is not used, so the
index is fully explainable. Nothing is invented: a missing or stale input is reported, never filled.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from awareness.markets.sentiment.stats import is_fresh, mean, percentile_rank, robust_z

HISTORY = timedelta(days=365)
LABELS = ((20, "extreme fear"), (40, "fear"), (60, "neutral"), (80, "greed"), (101, "extreme greed"))


def label_for(score: float | None) -> str | None:
    if score is None:
        return None
    return next(label for bound, label in LABELS if score < bound)


@dataclass(frozen=True)
class Component:
    key: str
    label: str
    indicator: str           # stored indicator id (or the numerator for a ratio)
    direction: int           # +1: higher = greed; -1: higher = fear
    max_age: timedelta
    provider: str
    divisor: str | None = None  # ratio components: indicator / divisor at matching timestamps


REGIME_COMPONENTS: tuple[Component, ...] = (
    Component("cnn_fng", "CNN Fear & Greed", "cnn_fear_greed", +1, timedelta(days=4), "sent.cnn_fng"),
    Component("vix_term", "VIX / VIX3M (term structure)", "vix", -1, timedelta(days=5), "sent.cboe_vix", divisor="vix3m"),
    Component("pc_equity", "CBOE equity put/call", "cboe.pc.equity", -1, timedelta(days=5), "sent.cboe_options"),
    Component("pc_index", "CBOE index put/call", "cboe.pc.index", -1, timedelta(days=5), "sent.cboe_options"),
    Component("skew", "CBOE SKEW", "cboe.skew", -1, timedelta(days=5), "sent.cboe_options"),
    Component("vvix", "VVIX", "cboe.vvix", -1, timedelta(days=5), "sent.cboe_options"),
    Component("hy_oas", "US high-yield OAS", "fred.BAMLH0A0HYM2", -1, timedelta(days=6), "sent.macro_risk"),
    Component("nfci", "Chicago Fed NFCI", "fred.NFCI", -1, timedelta(days=14), "sent.macro_risk"),
    Component("stlfsi", "St. Louis Fed stress index", "fred.STLFSI4", -1, timedelta(days=14), "sent.macro_risk"),
)


def crypto_components(base: str) -> tuple[Component, ...]:
    b = base.upper()
    return (
        Component("crypto_fng", "Crypto Fear & Greed", "crypto_fear_greed", +1, timedelta(days=3), "sent.crypto_fng"),
        Component("funding", f"{b} funding (Binance)", f"deriv.funding:{b}.binance", +1, timedelta(hours=26), "sent.crypto_derivs"),
        Component("lsr_global", f"{b} global long/short (Binance)", f"deriv.lsr_global:{b}.binance", +1, timedelta(hours=6), "sent.crypto_derivs"),
        Component("taker", f"{b} taker buy/sell (Binance)", f"deriv.taker:{b}.binance", +1, timedelta(hours=6), "sent.crypto_derivs"),
        Component("dvol", f"{b} implied vol (Deribit DVOL)", f"deriv.dvol:{b}.deribit", -1, timedelta(hours=26), "sent.crypto_derivs"),
        Component("pc_oi", f"{b} options put/call OI (Deribit)", f"deriv.pc_oi:{b}.deribit", -1, timedelta(hours=26), "sent.crypto_derivs"),
    )


def _series(store: Any, comp: Component, since: datetime) -> list[tuple[datetime, float]]:
    points = store.query_indicator(comp.indicator, since=since)
    if comp.divisor is None:
        return [(p.ts, float(p.value)) for p in points]
    denominators = {p.ts: float(p.value) for p in store.query_indicator(comp.divisor, since=since)}
    return [(p.ts, float(p.value) / denominators[p.ts]) for p in points if denominators.get(p.ts)]


def evaluate_component(store: Any, comp: Component, now: datetime) -> dict[str, Any]:
    series = _series(store, comp, now - HISTORY)
    row: dict[str, Any] = {"key": comp.key, "label": comp.label, "indicator": comp.indicator, "provider": comp.provider,
                           "direction": comp.direction, "value": None, "as_of": None, "percentile_1y": None,
                           "z_252": None, "score": None, "used": False, "reason": None}
    if not series:
        row["reason"] = "no data collected"
        return row
    as_of, value = series[-1]
    history = [v for _, v in series]
    pct = percentile_rank(value, history)
    row.update({"value": round(value, 6), "as_of": as_of.isoformat(), "percentile_1y": pct,
                "z_252": robust_z(value, history[-252:])})
    if not is_fresh(as_of, now, comp.max_age):
        row["reason"] = f"stale (older than {int(comp.max_age.total_seconds() // 3600)} h)"
        return row
    if pct is None:
        row["reason"] = "not enough history for a percentile (< 20 observations)"
        return row
    row["score"] = round(pct if comp.direction > 0 else 100.0 - pct, 1)
    row["used"] = True
    return row


def composite(store: Any, components: tuple[Component, ...], now: datetime) -> dict[str, Any]:
    rows = [evaluate_component(store, c, now) for c in components]
    used = [r["score"] for r in rows if r["used"]]
    score = round(mean(used), 1) if used else None  # type: ignore[arg-type]
    return {
        "score": score,
        "label": label_for(score),
        "components_used": len(used),
        "components_total": len(rows),
        "components": rows,
        "method": "mean of sign-aligned 1-year percentiles of fresh components (0 = extreme fear, 100 = extreme greed)",
    }


def regime(store: Any, now: datetime) -> dict[str, Any]:
    return composite(store, REGIME_COMPONENTS, now)


def crypto_regime(store: Any, base: str, now: datetime) -> dict[str, Any]:
    return composite(store, crypto_components(base), now)


def latest_table(store: Any, prefix: str, transform: Callable[[Any], dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Latest point of every indicator under ``prefix`` as rows (id suffix, value, as_of, meta)."""
    rows = []
    for p in store.latest_by_prefix(prefix):
        row = {"id": p.indicator[len(prefix):], "value": p.value, "as_of": p.ts.isoformat(), "meta": p.meta,
               "provider": p.source.provider}
        rows.append(transform(row) if transform else row)
    return rows


__all__ = ["REGIME_COMPONENTS", "Component", "composite", "crypto_components", "crypto_regime", "evaluate_component",
           "label_for", "latest_table", "regime"]
