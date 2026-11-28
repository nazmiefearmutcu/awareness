"""Symbol normalisation shared by the sentiment endpoints (v2).

News entities, KAP filings and terminal requests spell the same instrument differently: ``THYAO`` vs
``THYAO.IS``, ``BRK.B`` vs ``BRK-B``, ``BTCUSDT`` vs ``BTC``. :func:`symbol_variants` returns every
spelling stored anywhere, canonical first, so a lookup never misses rows because of a suffix.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

from awareness.markets.config import PACKAGE_DATA_DIR

_QUOTE_SUFFIXES = ("USDT", "USDC", "BUSD", "USD", "PERP")


@lru_cache(maxsize=1)
def bist_codes() -> frozenset[str]:
    path = PACKAGE_DATA_DIR / "entities" / "bist.yaml"
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return frozenset(str(i.get("code", "")).upper() for i in data.get("issuers") or [] if i.get("code"))


@lru_cache(maxsize=1)
def crypto_symbols() -> frozenset[str]:
    path = PACKAGE_DATA_DIR / "entities" / "crypto.yaml"
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return frozenset(str(c.get("symbol", "")).upper() for c in data.get("coins") or [] if c.get("symbol"))


def crypto_base(symbol: str) -> str | None:
    """``BTCUSDT`` / ``BTC-USD`` / ``BTC`` → ``BTC`` when it is a known coin, else None."""
    raw = symbol.strip().upper().replace("-", "").replace("/", "")
    if raw in crypto_symbols():
        return raw
    for suffix in _QUOTE_SUFFIXES:
        if raw.endswith(suffix) and raw[: -len(suffix)] in crypto_symbols():
            return raw[: -len(suffix)]
    return None


def canonical_symbol(symbol: str) -> str:
    """Canonical id: crypto base (BTC), BIST code with ``.IS``, US share class with ``-``."""
    raw = symbol.strip().upper()
    base = crypto_base(raw)
    if base:
        return base
    if raw.endswith(".IS"):
        return raw
    if raw in bist_codes():
        return f"{raw}.IS"
    return raw.replace(".", "-")


def symbol_variants(symbol: str) -> list[str]:
    """Every stored spelling of ``symbol``, canonical first, without duplicates."""
    canon = canonical_symbol(symbol)
    out = [canon]
    if canon.endswith(".IS"):
        out.append(canon[:-3])
    elif "-" in canon:
        out.append(canon.replace("-", "."))
    if crypto_base(canon):
        out.extend([f"{canon}USDT", f"{canon}-USD"])
    raw = symbol.strip().upper()
    if raw not in out:
        out.append(raw)
    return list(dict.fromkeys(out))


__all__ = ["bist_codes", "canonical_symbol", "crypto_base", "crypto_symbols", "symbol_variants"]
