# T10 — SEC-confirmed earnings (8-K item 2.02) and EPS actuals (XBRL)

Spec §6. The SEC is the authoritative "it happened, and when" source for US earnings: an 8-K with item 2.02
(Results of Operations) is filed when results are released; XBRL company facts carry the reported diluted EPS.

## Files
- Create `src/awareness/markets/calendar/sec_earnings.py` with **`SecEarningsCollector`**
- Create `tests/markets/v2/test_sec_earnings.py`, fixtures under `tests/markets/fixtures/v2/sec/`

## Sources (keyless, SEC fair-access: declared UA = `settings.sec_user_agent`, ≤ 10 req/s; use profile `"sec"`)
- `https://data.sec.gov/submissions/CIK<10-digit>.json` — `filings.recent` parallel arrays `form`, `filingDate`,
  `acceptanceDateTime`, `items`, `accessionNumber`, `reportDate`, `primaryDocument`. (The existing
  `calendar/sec_submissions.py` already fetches and decodes these for filings — reuse its helpers
  `decode_items`, and the ticker/CIK reference `awareness.markets.ref.sec_tickers.load_issuers(settings.ref_dir)`
  / `ticker_to_issuer`; do not modify those modules.)
- `https://data.sec.gov/api/xbrl/companyconcept/CIK<10-digit>/us-gaap/EarningsPerShareDiluted.json` — `units["USD/shares"]`
  rows with `fy`, `fp`, `form`, `filed`, `start`, `end`, `val`, `frame`.

## Behaviour
For each symbol in scope (watchlist equities ∪ symbols with an `earnings` event dated `today-10 … today` in the store,
any provider; cap 60 symbols per run, rotating with kv cursor `sec_earnings.cursor`):
1. From submissions: every 8-K (and 8-K/A) with item `2.02` filed in the last 400 days → an earnings event:
   `corp_event_id("earnings", symbol, <filingDate as date>)`, type `"earnings"`, `status="reported"`,
   `datetime_utc` = `acceptanceDateTime` (UTC), `time_of_day` = `"bmo"` if the acceptance time is before 09:30
   America/New_York on that day, `"amc"` if at/after 16:00, else `"dmh"`; fields: `sec_accession`,
   `sec_url` (`https://www.sec.gov/Archives/edgar/data/<cik>/<accession-no-dashes>/<primaryDocument>`),
   `reported_at` (ISO). Provider `"sec"`.
2. EPS actual: from companyconcept, take quarterly rows (`fp` in Q1/Q2/Q3, or `FY` adjusted: Q4 = FY − Q1 − Q2 − Q3
   only when all three quarters of that FY exist and units match; mark `eps_actual_derived: true`) whose `filed`
   date is within 0–45 days after the 8-K filing date and whose period `end` is before the filing date; attach
   `eps_actual` (val), `fiscal_period` (e.g. "2026Q3"), `period_end` to the matching reported event. Never guess
   when no row matches.
3. Store via `awareness.markets.calendar.corp_merge.upsert_merged` (SEC outranks every other provider, so a
   scheduled Zacks/Yahoo event with the same id becomes `reported`).
Also export a pure helper used later by reconciliation:
```python
def reported_dates(submissions: dict, *, since: date) -> list[tuple[date, datetime, str]]   # (filing date, acceptance UTC, accession)
def parse_eps_concept(payload: dict) -> list[dict]       # normalised quarterly rows (incl. derived Q4)
def build_earnings_events(symbol: str, cik: int, submissions: dict, eps_rows: list[dict], *, fetched_at, since) -> list[CorpEvent]
class SecEarningsCollector:
    name = "corp.sec_earnings"; interval_s = 3 * 3600; lock_group = "corp"
```

## Tests
Real fixtures: AAPL and MSFT submissions + EPS concept (trim submissions `filings.recent` arrays to the last 60
filings, keep structure). Verify AAPL 2026-11-02 8-K 2.02 → reported event with acceptance time and `amc`; EPS
match for the quarter; derived Q4 math; no event without item 2.02; collector with a fake fetcher.

## Live smoke (required)
Run once for the default watchlist against a temporary store; report each symbol's latest reported date, time of
day and EPS actual.

## Also: route `src/awareness/markets/routes/earnings.py` (pre-registered as "earnings")
`def register(router, api)` adding `GET /earnings/history/{symbol}?limit=<int, default 12, max 40>`:
- Symbol normalisation: upper-case, `.`→`-` except a `.IS` suffix; `THYAO` also matches `THYAO.IS`.
- Rows from `store.query_corp(...)` (type `earnings`, this symbol, date ≤ today, any provider), newest first, each:
  `{date, time_of_day, status, reported_at, fiscal_period, eps_actual, eps_estimate, eps_surprise_pct,
  revenue_actual, revenue_estimate, sec_url, sources: [{provider, url, fetched_at}]}` (missing values null — compute
  `eps_surprise_pct` only when both actual and estimate exist and estimate ≠ 0, rounded to 2 decimals, and only when
  no provider supplied it).
- For `.IS` symbols also include KAP financial-report disclosures from the store (type `filing`, provider `kap`,
  `fields` subject/class containing "Finansal Rapor" or form `FR`) as rows with `status: "reported"` and the KAP url
  (read-only on those rows; do not modify `calendar/kap.py`).
- Envelope providers `["corp.sec_earnings", "corp.zacks", "corp.yahoo", "corp.kap"]`; note when no rows.
Test it with FastAPI TestClient (`awareness.markets.app.create_app(settings, start_runner=False)` with a pre-filled
store at `settings.store_path`).
