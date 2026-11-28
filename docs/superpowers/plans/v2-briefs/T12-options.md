# T12 — CBOE put/call ratios and SKEW / VVIX

Spec §7.1. Put/call ratios are a core sentiment input that awareness lacks entirely.

## Files
- Create `src/awareness/markets/sentiment/options.py` with **`CboeOptionsCollector`**
- Create `tests/markets/v2/test_options.py`, fixtures under `tests/markets/fixtures/v2/cboe/`

## Sources (verified 2026-11-29 with the bot UA; robots.txt allows `/us/options/market_statistics/daily/`)
1. Daily market statistics page `https://www.cboe.com/us/options/market_statistics/daily/?dt=YYYY-MM-DD` — a
   Next.js page whose HTML contains an RSC payload (`self.__next_f.push([1,"…"])` strings) with
   `"optionsData":{"ratios":[{"name":"TOTAL PUT/CALL RATIO","value":"0.83"},{"name":"INDEX PUT/CALL RATIO","value":"1.08"},
   {"name":"EXCHANGE TRADED PRODUCTS PUT/CALL RATIO","value":"0.81"},{"name":"EQUITY PUT/CALL RATIO","value":"0.58"},
   {"name":"CBOE VOLATILITY INDEX (VIX) PUT/CALL RATIO","value":"0.90"},{"name":"SPX + SPXW + SPXO PUT/CALL RATIO","value":"1.09"}, …]`
   (2026-11-27). The payload strings are JSON-escaped inside JS (`\"`), so decode the pushed string chunks first
   (concatenate the `self.__next_f.push([1,"..."])` string literals and unescape them with `json.loads('"' + s + '"')`),
   then locate the `"ratios":[…]` array and parse it. Also extract volume tables if they are present in the same
   payload (total/index/equity call & put volume) — optional; store them in `meta`.
   Verify which date the page reports (the page's own date field) — use THAT date, not the requested one; when the
   requested day is a holiday/weekend the page may show another date (dedupe by ts).
2. History CSVs (verified by an earlier probe): `https://cdn.cboe.com/api/global/us_indices/daily_prices/SKEW_History.csv`
   and `.../VVIX_History.csv` (header `DATE,OPEN,HIGH,LOW,CLOSE` or `DATE,SKEW` — check). The existing
   `awareness.markets.sentiment.indicators.parse_cboe_history_csv` parses the OHLC variant — reuse it if it fits,
   else write `parse_single_value_history_csv` for 2-column files.

## Indicators (ids are binding)
`cboe.pc.total`, `cboe.pc.equity`, `cboe.pc.index`, `cboe.pc.etp`, `cboe.pc.vix`, `cboe.pc.spx` (daily, ts =
`awareness.markets.sentiment.indicators._cboe_stamp(day)`), `cboe.skew`, `cboe.vvix` (daily close). Source
`ProviderRef(provider="cboe", url=…, fetched_at=…)`.

## Collector `CboeOptionsCollector`
`name="sent.cboe_options"`, `interval_s=21600`, `lock_group=None`.
- Each run: fetch the daily page for the last 3 business days that are missing in the store
  (`store.query_indicator("cboe.pc.total", since=...)`), plus SKEW and VVIX CSVs (whole history first time, then
  keep only the last 400 days on subsequent runs — filter before upsert).
- Backfill: when the store has fewer than 250 `cboe.pc.total` points, fetch up to 30 earlier business days per run
  (walking backwards from the oldest stored day, kv cursor `cboe.pc.backfill_cursor`), so a year fills within ~9
  runs. Sequential, polite.
- Any single failure is a note; all failing → FetchError.

## Tests
Real fixtures: one daily page (trim the HTML to the script chunks that contain `optionsData` — but keep them
byte-exact), SKEW and VVIX CSV heads (last 300 lines). Parser returns 6 ratios with correct values and the page
date; malformed payload → empty + reason; collector with fake fetcher writes points; backfill cursor advances.

## Live smoke (required)
Run once on a temp store; report the latest ratios and how many backfill days were fetched.
