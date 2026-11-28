# T15 — Crypto derivatives positioning (Binance, Bybit, Deribit)

Spec §7.2. Funding, open interest, long/short ratios, taker flow and implied volatility for the crypto watchlist.

## Files
- Create `src/awareness/markets/sentiment/crypto_derivs.py` with **`CryptoDerivativesCollector`**
- Create `tests/markets/v2/test_crypto_derivs.py`, fixtures under `tests/markets/fixtures/v2/crypto/`

## Sources (public, keyless, verified 2026-11-28)
- Binance USDⓈ-M futures (`https://fapi.binance.com`): `/fapi/v1/premiumIndex?symbol=BTCUSDT` (current funding,
  mark), `/fapi/v1/fundingRate?symbol=BTCUSDT&limit=100`, `/futures/data/openInterestHist?symbol=BTCUSDT&period=1h&limit=200`,
  `/futures/data/globalLongShortAccountRatio?symbol=BTCUSDT&period=1h&limit=200`,
  `/futures/data/topLongShortPositionRatio?symbol=BTCUSDT&period=1h&limit=200`,
  `/futures/data/takerlongshortRatio?symbol=BTCUSDT&period=1h&limit=200`.
- Bybit v5 (`https://api.bybit.com`): `/v5/market/funding/history?category=linear&symbol=BTCUSDT&limit=100`,
  `/v5/market/account-ratio?category=linear&symbol=BTCUSDT&period=1h&limit=200`,
  `/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=1h&limit=200`.
- Deribit (`https://www.deribit.com/api/v2/public`): `get_volatility_index_data?currency=BTC&start_timestamp=..&end_timestamp=..&resolution=3600`
  (DVOL candles), `get_book_summary_by_currency?currency=BTC&kind=option` (sum open_interest of puts vs calls →
  put/call OI ratio; instrument names end with `-P` / `-C`).
- Symbols: base assets from the watchlist that are crypto (`BTC`, `ETH`, `SOL` by default; detect via the entity
  data `src/awareness/markets/data/entities/crypto.yaml` ids, read-only) → `<BASE>USDT` on Binance/Bybit; Deribit only
  BTC and ETH (SOL options if listed — check; else skip with a note).
- Regional blocks: a 451/403 from Binance means the venue is unavailable from this location — note it and continue
  with the others (do not route around it).

## Indicators (binding ids; ts = provider timestamp, UTC)
`deriv.funding:<BASE>.binance` (rate per 8h, as a fraction), `deriv.oi:<BASE>.binance` (contracts, meta
`oi_value_usd`), `deriv.lsr_global:<BASE>.binance`, `deriv.lsr_top:<BASE>.binance`, `deriv.taker:<BASE>.binance`
(buy/sell volume ratio), `deriv.funding:<BASE>.bybit`, `deriv.lsr:<BASE>.bybit` (buyRatio/sellRatio),
`deriv.oi:<BASE>.bybit`, `deriv.dvol:<BASE>.deribit` (close), `deriv.pc_oi:<BASE>.deribit` (put OI / call OI, ts =
fetch time floored to the hour, meta {put_oi, call_oi, instruments}). Providers `"binance"`, `"bybit"`, `"deribit"`.

## Collector
`name="sent.crypto_derivs"`, `interval_s=3600`, `lock_group=None`; ~13 requests per base per run; sequential per
venue; per-endpoint failures are notes; everything failing → FetchError. Keep 120 days (prune older points of
the `deriv.` prefix is done elsewhere; just don't fetch more than the listed limits).

## Tests
One real fixture per endpoint for BTC (trim long arrays to ~30 rows); parsers produce the right ids/values/ts; put/call
OI aggregation on the Deribit fixture; 451 handling; collector run with a fake fetcher.

## Live smoke (required)
Run once on a temp store; report current funding (both venues), OI, global L/S, DVOL and put/call OI for BTC and ETH.
