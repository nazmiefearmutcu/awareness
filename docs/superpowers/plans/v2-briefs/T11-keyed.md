# T11 — Optional-key corporate calendars (Alpha Vantage, Finnhub)

Spec §2 (3) and §6. Owner approved optional free keys. Keyless remains the default: without a key the collector
is not scheduled (its `enabled(settings)` returns False) and nothing is invented.

## Files
- Create `src/awareness/markets/calendar/keyed.py` with **`AlphaVantageCalendarCollector`** and **`FinnhubCalendarCollector`**
- Create `tests/markets/v2/test_keyed.py`, fixtures under `tests/markets/fixtures/v2/keyed/`

## Alpha Vantage (`settings.alphavantage_api_key`)
- `GET https://www.alphavantage.co/query?function=EARNINGS_CALENDAR&horizon=3month&apikey=<key>` → CSV
  `symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay` (timeOfTheDay: `pre-market`,
  `post-market`, empty). `function=IPO_CALENDAR` → CSV `symbol,name,ipoDate,priceRangeLow,priceRangeHigh,currency,exchange`.
- Free tier: 25 requests/day → the collector runs every 12 h and makes exactly 2 requests. Error payloads come as
  JSON `{"Information": ...}` / `{"Note": ...}` / `{"Error Message": ...}` with HTTP 200 → raise FetchError with the
  message (do not parse as CSV).
- Fixture: you have no key. Capture the documented sample with `apikey=demo` (the demo key works for these two
  documented example calls; verified 200 CSV for EARNINGS_CALENDAR) ONLY to obtain a real fixture for tests — the
  collector itself must never use `demo`.
- Events: earnings → `corp_event_id("earnings", symbol, reportDate)`, status `"scheduled"`, time_of_day
  `bmo`/`amc`/`unknown`, fields `eps_estimate`, `fiscal_period_end`, `currency`; IPO →
  `corp_event_id("ipo", symbol or None, ipoDate, name)`, type `"ipo"`, status `"scheduled"`, fields
  `price_low`, `price_high`, `currency`, `exchange`. Provider `"alphavantage"`.

## Finnhub (`settings.finnhub_api_key`)
- `GET https://finnhub.io/api/v1/calendar/earnings?from=<YYYY-MM-DD>&to=<YYYY-MM-DD>&token=<key>` →
  `{"earningsCalendar":[{"date","epsActual","epsEstimate","hour" ("bmo"|"amc"|"dmh"|""),"quarter","revenueActual",
  "revenueEstimate","symbol","year"}]}`; `GET .../calendar/ipo?from=..&to=..&token=..` → `{"ipoCalendar":[{"date",
  "exchange","name","numberOfShares","price","status","symbol","totalSharesValue"}]}`.
- Window today−7 … today+30; free tier 60 req/min → 2 requests per run, interval 6 h. Status: `epsActual` present →
  `"reported"`, else `"scheduled"`; IPO status mapping `priced`→`priced`, `expected`→`scheduled`, `filed`→`filed`,
  `withdrawn`→`withdrawn`. Fields: `eps_estimate`, `eps_actual`, `revenue_estimate`, `revenue_actual`,
  `fiscal_period` ("<year>Q<quarter>"), IPO `price`, `shares`, `deal_value`, `exchange`. Provider `"finnhub"`.
- Fixture: no key available → write the parser against the documented response shape and build the test fixture
  as a SMALL JSON file whose header comment field `"_note": "shape from Finnhub API docs, values illustrative"` makes
  clear it is not captured data. This is the single exception to the "real fixtures" rule; say so in the report.

## Common
- `@classmethod def enabled(cls, settings) -> bool: return bool(settings.<key>)`.
- Collectors: names `corp.alphavantage` (interval 43200) and `corp.finnhub` (interval 21600), lock_group `"corp"`,
  store via `corp_merge.upsert_merged`. Never log the key; strip it from any URL placed in `ProviderRef.url`
  (replace the value with `***`).

## Tests
Parsers on fixtures; error-JSON → FetchError; enabled() true/false; key never appears in ProviderRef.url or notes;
collector run with a fake fetcher.
