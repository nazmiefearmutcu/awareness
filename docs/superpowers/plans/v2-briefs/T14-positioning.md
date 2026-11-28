# T14 — Futures positioning (CFTC COT) and short-sale volume (FINRA)

Spec §7.2 and §7.3 (short volume section).

## Files
- Create `src/awareness/markets/sentiment/positioning.py` with **`CftcCotCollector`** and **`FinraShortVolumeCollector`**
- Create `src/awareness/markets/data/cot_markets.yaml`
- Create `tests/markets/v2/test_positioning.py`, fixtures under `tests/markets/fixtures/v2/cftc/` and `.../finra/`

## A. CFTC Commitments of Traders (Socrata, keyless, verified 200; latest report 2026-11-17)
- Traders in Financial Futures (futures only): `https://publicreporting.cftc.gov/resource/gpe5-46if.json`;
  Disaggregated (futures only): `https://publicreporting.cftc.gov/resource/72hh-3qpy.json`;
  Legacy (futures only): `https://publicreporting.cftc.gov/resource/6dca-aqww.json`.
  Verify the dataset ids and field names on real responses (e.g. `report_date_as_yyyy_mm_dd`,
  `cftc_contract_market_code`, `market_and_exchange_names`, `open_interest_all`, TFF `lev_money_positions_long`,
  `lev_money_positions_short`, `asset_mgr_positions_long/short`, `dealer_positions_long/short`; disaggregated
  `m_money_positions_long_all`, `m_money_positions_short_all`, `prod_merc_positions_long/short`).
  Query with SoQL: `?$where=cftc_contract_market_code in('13874A', ...)&$order=report_date_as_yyyy_mm_dd DESC&$limit=…`.
- `data/cot_markets.yaml`: key → {name, report (tff|disagg|legacy), contract_market_code, trader group}. Cover:
  ES (E-mini S&P 500), NQ (E-mini Nasdaq-100), RTY, ZN (10y note), ZB, ZT, 6E (EUR), 6J (JPY), 6B (GBP), 6C, 6A,
  BTC (CME Bitcoin), ETH (CME Ether), CL (WTI crude), NG, GC (gold), SI (silver), HG (copper). Verify each code on a
  real response (report the verification). TFF markets use leveraged funds (and asset managers in meta);
  disaggregated markets use managed money.
- Indicators: `cot.<KEY>.net` (long − short of the primary group, contracts), `cot.<KEY>.net_pct_oi` (net / open
  interest × 100); meta: long, short, open_interest, report, group, other groups' net; ts = report date 20:30 UTC
  (Friday release is not the as-of date: use `report_date_as_yyyy_mm_dd` as ts). Provider `"cftc"`.
- First run backfills 3 years (one SoQL request per report type, `$limit` large enough); later runs fetch the last
  8 weeks. `name="sent.cftc_cot"`, `interval_s=43200`.

## B. FINRA daily short sale volume (keyless, verified)
- `https://cdn.finra.org/equity/regsho/daily/CNMSshvol<YYYYMMDD>.txt` — pipe-delimited:
  `Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market`; last line may be a record count. Holidays/weekends
  return 403/404 — that is a normal "no file" (note it; it must not count as a provider failure and must not trip
  HostGuard: use `guard_scope="finra-daily"` and treat 403/404 for a non-trading day as absent).
- Symbol universe per day (keeps the table small): watchlist equities ∪ symbols with corporate events in
  [today−7, today+30] ∪ the top 300 symbols by TotalVolume that day. Indicator `finra.shvol:<SYMBOL>` value =
  ShortVolume / TotalVolume (0–1), meta {short_volume, short_exempt_volume, total_volume}; ts = trade date 21:00 UTC.
  Provider `"finra"`. Symbols: `BRK.B` style in the file → normalise to `BRK-B`.
- Runs daily-ish (`name="sent.finra_shvol"`, `interval_s=21600`): fetch any of the last 5 trading days not yet stored;
  backfill up to 15 older days per run until 120 trading days exist.

## Tests
Real fixtures: one TFF + one disaggregated response (trim to ~20 rows), one FINRA daily file trimmed to ~400 lines
(keep header, AAPL, NVDA, BRK.B if present, and the trailer). Net math; universe selection; holiday 403/404 handling;
collector runs with a fake fetcher; COT code mapping loaded from YAML.

## Live smoke (required)
Run both once on a temp store; report latest COT net for ES, ZN, GC, CL, BTC and the latest short-volume ratio for
the watchlist equities.
