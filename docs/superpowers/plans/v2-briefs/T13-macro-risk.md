# T13 — Macro risk indicators (FRED keyless CSV, US Treasury yield curve)

Spec §7.1. Credit spreads, financial-conditions and stress indices and the yield curve feed the risk-appetite
composite.

## Files
- Create `src/awareness/markets/sentiment/macro_risk.py` with **`MacroRiskCollector`**
- Create `tests/markets/v2/test_macro_risk.py`, fixtures under `tests/markets/fixtures/v2/macro/`

## Sources
1. FRED keyless CSV: `https://fred.stlouisfed.org/graph/fredgraph.csv?id=<SERIES>&cosd=<YYYY-MM-DD>` (verified 200;
   header `observation_date,<SERIES>`; `.` = missing value → skip). Series (binding): `BAMLH0A0HYM2` (US HY OAS),
   `BAMLC0A0CM` (US IG OAS), `NFCI` (Chicago Fed NFCI, weekly), `STLFSI4` (St. Louis stress, weekly), `T10Y2Y`,
   `T10Y3M`, `DGS10`, `DGS2`, `VIXCLS` (cross-check only), `DTWEXBGS` (broad dollar index). With
   `settings.fred_api_key` you may use the official JSON API instead (same output).
   First run: `cosd` = today − 5 years; later runs: last stored date − 10 days.
2. US Treasury daily par yield curve XML:
   `https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value_month=<YYYYMM>`
   (verified 200, last 2026-11-27). Entries carry `d:NEW_DATE` and `d:BC_1MONTH`, `BC_3MONTH`, `BC_6MONTH`, `BC_1YEAR`,
   `BC_2YEAR`, `BC_5YEAR`, `BC_10YEAR`, `BC_30YEAR` (verify element names on the fixture). Fetch the current and
   previous month each run; backfill 24 months on the first run (one request per month, sequential).

## Indicators (binding ids)
`fred.<SERIES>` (value as published, ts = observation date 00:00 UTC, `meta={"frequency": "daily|weekly"}`),
`ust.yield:<TENOR>` with TENOR in `1M,3M,6M,1Y,2Y,5Y,10Y,30Y` (ts = curve date 21:00 UTC), plus
`ust.slope:2s10s` (10Y − 2Y, percentage points) and `ust.slope:3m10y`. Providers: `"fred"`, `"treasury"`.

## Collector
`name="sent.macro_risk"`, `interval_s=21600`, `lock_group=None`; a failing series/month is a note; all failing →
FetchError.

## Pure functions
`parse_fred_csv(text, series) -> list[tuple[date, float]]`, `parse_treasury_xml(xml_bytes) -> list[dict]` (date +
tenor yields), `points_from_fred(...)`, `points_from_curve(...)`.

## Tests
Real fixtures (trim FRED CSVs to the last ~2 years; one Treasury month XML); missing values; slope math;
collector with a fake fetcher; incremental `cosd`.

## Live smoke (required)
Run once on a temp store; report the latest value and date of every series and the latest curve.
