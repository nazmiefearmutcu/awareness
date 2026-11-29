"""``GET /v1/markets/status`` — dataset-level freshness (spec v2 §3).

One row per dataset a trader relies on: when its newest record is from, the freshness SLA, a verdict
(``fresh`` | ``stale`` | ``down`` | ``empty``) and the providers that feed it with their health. Provider
health says whether a collector ran; this endpoint says whether the DATA is current — the two differ
when a provider "succeeds" with nothing new, or when a dead provider's old rows still fill a table.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from awareness.markets.http import cooling_hosts


@dataclass(frozen=True)
class Dataset:
    name: str
    description: str
    fresh_within: timedelta
    down_after: timedelta
    providers: tuple[str, ...]
    newest: Callable[[Any, datetime], datetime | None]


def _news(store: Any, now: datetime) -> datetime | None:
    return store.latest_news_published("standard", not_after=now)


def _econ(store: Any, _now: datetime) -> datetime | None:
    return store.latest_updated("econ_events")


def _corp(store: Any, _now: datetime) -> datetime | None:
    return store.latest_updated("corp_events")


def _latest(*prefixes: str) -> Callable[[Any, datetime], datetime | None]:
    def newest(store: Any, now: datetime) -> datetime | None:
        stamps = [t for p in prefixes if (t := store.latest_indicator_ts(p)) is not None and t <= now + timedelta(days=1)]
        return max(stamps) if stamps else None

    return newest


DATASETS: tuple[Dataset, ...] = (
    Dataset("news", "standard+ news (newest publication time)", timedelta(hours=2), timedelta(hours=12),
            ("news.feeds", "news.gnews"), _news),
    Dataset("econ", "economic calendar (last change by any provider)", timedelta(hours=2), timedelta(hours=24),
            ("econ.mql5", "econ.forexfactory", "econ.us_actuals", "econ.census", "econ.bea", "econ.central_banks",
             "econ.kalshi", "econ.reconcile"), _econ),
    Dataset("corp", "corporate calendar (last change by any provider)", timedelta(hours=8), timedelta(hours=48),
            ("corp.zacks", "corp.yahoo", "corp.sec_earnings", "corp.sec_ipo", "corp.kap", "corp.kap_expected",
             "corp.alphavantage", "corp.finnhub", "corp.reconcile"), _corp),
    Dataset("sentiment.market", "fear & greed, VIX term structure, put/call, macro risk", timedelta(days=2),
            timedelta(days=5), ("sent.cnn_fng", "sent.cboe_vix", "sent.cboe_options", "sent.macro_risk", "sent.crypto_fng"),
            _latest("cnn_fear_greed", "vix", "cboe.pc.", "fred.", "crypto_fear_greed")),
    Dataset("sentiment.positioning", "COT, short volume, crypto derivatives", timedelta(days=2), timedelta(days=9),
            ("sent.cftc_cot", "sent.finra_shvol", "sent.crypto_derivs"), _latest("deriv.", "finra.shvol:", "cot.")),
    Dataset("sentiment.social", "social buzz and polarity", timedelta(hours=8), timedelta(days=2),
            ("sent.apewisdom", "sent.tradestie", "sent.stocktwits"), _latest("social.")),
)


def verdict(newest: datetime | None, now: datetime, ds: Dataset) -> str:
    if newest is None:
        return "empty"
    age = now - newest
    if age <= ds.fresh_within:
        return "fresh"
    if age <= ds.down_after:
        return "stale"
    return "down"


def dataset_status(store: Any, api: Any, now: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for ds in DATASETS:
        newest = ds.newest(store, now)
        rows.append(
            {
                "dataset": ds.name,
                "description": ds.description,
                "newest_at": newest.isoformat() if newest else None,
                "age_minutes": round((now - newest).total_seconds() / 60, 1) if newest else None,
                "fresh_within_minutes": int(ds.fresh_within.total_seconds() // 60),
                "status": verdict(newest, now, ds),
                "providers": [p for p in api.providers(ds.providers) if p["status"] != "never"],
            }
        )
    return rows


def register(router: Any, api: Any) -> None:
    @router.get("/status")
    def status() -> dict[str, Any]:
        store = api.get_store()
        now = api.now()
        rows = dataset_status(store, api, now)
        notes = [f"{r['dataset']}: {r['status']}" for r in rows if r["status"] in ("stale", "down", "empty")]
        # getattr: API objects built without the NLP hook (and some test doubles) must not crash /status.
        nlp = getattr(api, "get_nlp_status", lambda: None)()
        if nlp and nlp.get("degraded"):
            notes.extend(f"nlp: {reason['message']}" for reason in nlp["reasons"])
        return api.envelope(rows, notes=notes, cooling_hosts=cooling_hosts(store, now), nlp=nlp)


__all__ = ["DATASETS", "dataset_status", "register", "verdict"]
