"""``GET /v1/markets/sentiment/symbol/{symbol}`` — the per-symbol sentiment card."""

from __future__ import annotations

from typing import Any

from awareness.markets.sentiment.symbol_card import symbol_card

PROVIDERS = ["news.feeds", "news.gnews", "sent.tradestie", "sent.stocktwits", "sent.apewisdom", "sent.finra_shvol",
             "sent.insider_form4", "sent.crypto_derivs", "sent.wiki_attention"]


def register(router: Any, api: Any) -> None:
    @router.get("/sentiment/symbol/{symbol}")
    def sentiment_symbol(symbol: str) -> dict[str, Any]:
        card = symbol_card(api.get_store(), symbol, api.now())
        notes = [f"{name}: {sec['reason']}" for name, sec in card["sections"].items() if not sec.get("available")]
        return api.envelope(card, providers=PROVIDERS, notes=notes, count=None)
