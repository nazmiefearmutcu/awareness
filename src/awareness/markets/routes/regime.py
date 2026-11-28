"""``GET /v1/markets/sentiment/regime`` — composite risk appetite (+ crypto) with every component explained."""

from __future__ import annotations

from typing import Any

from fastapi import Query

from awareness.markets.sentiment.composite import REGIME_COMPONENTS, crypto_regime, regime


def register(router: Any, api: Any) -> None:
    @router.get("/sentiment/regime")
    def sentiment_regime(crypto: str = Query(default="BTC,ETH", description="comma-separated coins")) -> dict[str, Any]:
        store = api.get_store()
        now = api.now()
        data = {"market": regime(store, now), "crypto": {}}
        for base in [c.strip().upper() for c in crypto.split(",") if c.strip()][:5]:
            data["crypto"][base] = crypto_regime(store, base, now)
        notes = []
        if data["market"]["components_used"] < 3:
            notes.append(f"only {data['market']['components_used']} fresh market components; the index is indicative")
        providers = sorted({c.provider for c in REGIME_COMPONENTS} | {"sent.crypto_derivs", "sent.crypto_fng"})
        return api.envelope(data, providers=providers, notes=notes, count=None)
