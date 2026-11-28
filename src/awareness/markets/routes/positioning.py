"""``GET /v1/markets/sentiment/positioning`` — futures COT, CBOE put/call, FINRA short volume, crypto derivatives."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import Query

from awareness.markets.sentiment.composite import latest_table
from awareness.markets.sentiment.stats import mean, percentile_rank, robust_z
from awareness.markets.sentiment.symbols import canonical_symbol


def _cot_rows(store: Any, now: Any) -> list[dict[str, Any]]:
    rows = []
    for p in store.latest_by_prefix("cot."):
        if not p.indicator.endswith(".net"):
            continue
        key = p.indicator[len("cot."):-len(".net")]
        history = [q.value for q in store.query_indicator(p.indicator, since=now - timedelta(days=3 * 365))]
        pct_oi = store.latest_indicator(f"cot.{key}.net_pct_oi")
        rows.append({"market": key, "net": p.value, "net_pct_oi": pct_oi.value if pct_oi else None,
                     "percentile_3y": percentile_rank(p.value, history), "report_date": p.ts.date().isoformat(),
                     "group": p.meta.get("group"), "report": p.meta.get("report"), "provider": "sent.cftc_cot"})
    return sorted(rows, key=lambda r: r["market"])


def _short_volume(store: Any, symbols: list[str], now: Any) -> list[dict[str, Any]]:
    out = []
    for sym in symbols:
        points = store.query_indicator(f"finra.shvol:{sym}", since=now - timedelta(days=120))
        if not points:
            continue
        hist = [p.value for p in points[:-1]]
        out.append({"symbol": sym, "ratio": round(points[-1].value, 4), "mean_20d": round(mean(hist[-20:]), 4) if hist else None,  # type: ignore[arg-type]
                    "z": robust_z(points[-1].value, hist), "as_of": points[-1].ts.isoformat(), "provider": "sent.finra_shvol"})
    return out


def register(router: Any, api: Any) -> None:
    @router.get("/sentiment/positioning")
    def sentiment_positioning(symbols: str | None = Query(default=None, description="short-volume symbols (default: watchlist)")) -> dict[str, Any]:
        store = api.get_store()
        now = api.now()
        wanted = [canonical_symbol(s) for s in (symbols.split(",") if symbols else store.get_watchlist()) if s.strip()]
        data = {
            "cot": _cot_rows(store, now),
            "put_call": latest_table(store, "cboe.pc."),
            "short_volume": _short_volume(store, wanted, now),
            "crypto_derivatives": latest_table(store, "deriv."),
        }
        notes = [f"{k}: no data collected yet" for k, v in data.items() if not v]
        return api.envelope(data, providers=["sent.cftc_cot", "sent.cboe_options", "sent.finra_shvol", "sent.crypto_derivs"],
                            notes=notes, count=None)
