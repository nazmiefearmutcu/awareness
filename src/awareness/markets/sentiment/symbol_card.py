"""Per-symbol sentiment card (spec v2 §7.3).

Sections — each with provenance, ``as_of`` and ``available: False`` + ``reason`` when missing:
news tone, social (WSB via tradestie, StockTwits, ApeWisdom), short volume (FINRA), insider (SEC Form 4),
crypto positioning (derivatives), attention (Wikipedia pageviews). The composite is the plain mean of the
available directional signals (each in [-1, 1]) and lists exactly which ones it used.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from awareness.markets.sentiment.stats import clip, mean, robust_z
from awareness.markets.sentiment.symbols import canonical_symbol, crypto_base, symbol_variants
from awareness.markets.store import EntitySentimentRow, NewsQuery

NEWS_WINDOW = timedelta(days=7)
NEWS_BASELINE = timedelta(days=30)
MIN_NEWS = 3


def _unavailable(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def news_rows(store: Any, variants: list[str], since: datetime, until: datetime) -> list[EntitySentimentRow]:
    """Entity-sentiment rows for any spelling of the symbol, plus the item sentiment of headlines that name the
    symbol but carry no entity-level score (so a title mention is never "0 rows")."""
    by_news: dict[str, EntitySentimentRow] = {}
    for eid in variants:
        for row in store.entity_sentiment_rows(eid, since, until):
            by_news.setdefault(row.news_id, row)
    items, _ = store.query_news(NewsQuery(symbols=variants, since=since, until=until, min_quality="standard",
                                          limit=500, collapse_stories=False))
    for item in items:
        if item.id in by_news or item.sentiment is None:
            continue
        scored = next((item.entity_sentiment[v] for v in variants if v in item.entity_sentiment), None) or item.sentiment
        by_news[item.id] = EntitySentimentRow(
            news_id=item.id, entity_id=variants[0], score=scored.score, label=scored.label, confidence=scored.confidence,
            published_at=item.published_at, quality_score=item.quality_score, publisher_id=item.publisher_id,
        )
    return sorted(by_news.values(), key=lambda r: r.published_at)


def news_section(store: Any, variants: list[str], now: datetime) -> dict[str, Any]:
    from awareness.markets.sentiment.aggregate import summarize_entity_sentiment

    rows = news_rows(store, variants, now - NEWS_WINDOW, now)
    baseline = news_rows(store, variants, now - NEWS_BASELINE, now - timedelta(days=1))
    report = summarize_entity_sentiment(rows, entity_id=variants[0], now=now, window=NEWS_WINDOW, bucket="1d",
                                        baseline_rows=baseline)
    if report.count == 0:
        return _unavailable("no scored standard+ news in the last 7 days")
    headlines, _ = store.query_news(NewsQuery(symbols=variants, since=now - NEWS_WINDOW, limit=5, collapse_stories=True))
    out = report.to_dict()
    out.update({
        "available": True,
        "low_sample": report.count < MIN_NEWS,
        "signal": round(clip(report.weighted_mean or 0.0), 3) if report.weighted_mean is not None else None,
        "headlines": [{"id": h.id, "title": h.title, "publisher_name": h.publisher_name, "url": h.url,
                       "published_at": h.published_at.isoformat(), "substance": h.substance,
                       "sentiment": h.sentiment.model_dump() if h.sentiment else None} for h in headlines],
        "provider": "news.feeds",
    })
    out.pop("series", None)
    return out


def _latest(store: Any, indicator: str) -> Any:
    return store.latest_indicator(indicator)


def social_section(store: Any, symbol: str, now: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {"available": False}
    signals: list[float] = []
    wsb = _latest(store, f"social.wsb:{symbol}")
    if wsb is not None and now - wsb.ts <= timedelta(days=3):
        out["wsb"] = {"score": wsb.value, "comments": wsb.meta.get("comments"), "sentiment": wsb.meta.get("sentiment"),
                      "as_of": wsb.ts.isoformat(), "provider": "sent.tradestie"}
        signals.append(clip(float(wsb.value) * 2))
    st = _latest(store, f"social.stocktwits:{symbol}")
    if st is not None and now - st.ts <= timedelta(hours=36):
        out["stocktwits"] = {"bull_share": st.value, "messages": st.meta.get("messages"),
                             "rate_per_hour": st.meta.get("rate_per_hour"), "as_of": st.ts.isoformat(),
                             "provider": "sent.stocktwits"}
        signals.append(clip(float(st.value) * 2 - 1))
    for universe in ("stocks", "crypto"):
        ape = _latest(store, f"social.{universe}.mentions:{symbol}")
        if ape is not None and now - ape.ts <= timedelta(days=2):
            out["apewisdom"] = {"rank": ape.meta.get("rank"), "mentions": round(ape.value),
                                "mentions_24h_ago": ape.meta.get("mentions_24h_ago"), "as_of": ape.ts.isoformat(),
                                "provider": "sent.apewisdom"}
            break
    if len(out) > 1:
        out["available"] = True
        out["signal"] = round(mean(signals), 3) if signals else None  # type: ignore[arg-type]
    else:
        out["reason"] = "no WSB, StockTwits or ApeWisdom data for this symbol in the recent window"
    return out


def short_volume_section(store: Any, symbol: str, now: datetime) -> dict[str, Any]:
    points = store.query_indicator(f"finra.shvol:{symbol}", since=now - timedelta(days=120))
    if not points:
        return _unavailable("no FINRA short-volume data (symbol outside the tracked universe or not US-listed)")
    latest = points[-1]
    history = [p.value for p in points[:-1]]
    recent20 = history[-20:]
    z = robust_z(latest.value, history)
    return {"available": True, "ratio": round(latest.value, 4), "mean_20d": round(mean(recent20), 4) if recent20 else None,  # type: ignore[arg-type]
            "z": z, "as_of": latest.ts.isoformat(), "provider": "sent.finra_shvol",
            "signal": round(clip(-(z or 0.0) / 3), 3) if z is not None else None}


def insider_section(store: Any, symbol: str, now: datetime) -> dict[str, Any]:
    points = store.query_indicator(f"insider.tx:{symbol}", since=now - timedelta(days=90))
    if not points:
        return _unavailable("no open-market Form 4 transactions in 90 days (or symbol not tracked)")
    buy_v = sum(float(p.meta.get("buy_value_usd") or 0) for p in points)
    sell_v = sum(float(p.meta.get("sell_value_usd") or 0) for p in points)
    net_shares = sum(float(p.value) for p in points)
    net_value = buy_v - sell_v
    signal = clip(net_value / max(abs(buy_v) + abs(sell_v), 1.0)) if (buy_v or sell_v) else None
    return {"available": True, "net_shares_90d": net_shares, "buy_value_usd_90d": buy_v, "sell_value_usd_90d": sell_v,
            "transactions": len(points), "last_date": points[-1].ts.date().isoformat(), "provider": "sent.insider_form4",
            "signal": round(signal, 3) if signal is not None else None}


def crypto_section(store: Any, base: str, now: datetime) -> dict[str, Any]:
    from awareness.markets.sentiment.composite import crypto_regime

    reg = crypto_regime(store, base, now)
    if not reg["components_used"]:
        return _unavailable("no fresh derivatives data for this coin")
    score = reg["score"]
    return {"available": True, **reg, "signal": round((score - 50) / 50, 3) if score is not None else None}


def attention_section(store: Any, symbol: str, now: datetime) -> dict[str, Any]:
    points = store.query_indicator(f"attention.wiki:{symbol}", since=now - timedelta(days=120))
    if len(points) < 14:
        return _unavailable("no Wikipedia pageview history for this symbol")
    last7 = [p.value for p in points[-7:]]
    base = [p.value for p in points[:-7]]
    avg7 = mean(last7)
    return {"available": True, "views_7d_avg": round(avg7, 1) if avg7 is not None else None,
            "z": robust_z(avg7, base) if avg7 is not None else None, "as_of": points[-1].ts.isoformat(),
            "provider": "sent.wiki_attention", "signal": None}


def symbol_card(store: Any, symbol: str, now: datetime) -> dict[str, Any]:
    canon = canonical_symbol(symbol)
    variants = symbol_variants(symbol)
    base = crypto_base(canon)
    sections: dict[str, dict[str, Any]] = {
        "news": news_section(store, variants, now),
        "social": social_section(store, canon, now),
    }
    if base:
        sections["positioning"] = crypto_section(store, base, now)
    else:
        sections["short_volume"] = short_volume_section(store, canon, now)
        sections["insider"] = insider_section(store, canon, now)
    sections["attention"] = attention_section(store, canon, now)
    used = {k: v["signal"] for k, v in sections.items() if v.get("available") and v.get("signal") is not None}
    score = mean(list(used.values()))
    composite = {
        "score": round(score, 3) if score is not None else None,
        "label": None if score is None else ("bullish" if score > 0.2 else "bearish" if score < -0.2 else "neutral"),
        "used": sorted(used),
        "method": "mean of available directional signals in [-1, 1]",
    }
    return {"symbol": canon, "variants": variants, "as_of": now.isoformat(), "composite": composite, "sections": sections,
            "available_sections": sum(1 for v in sections.values() if v.get("available"))}


__all__ = ["news_rows", "symbol_card"]
