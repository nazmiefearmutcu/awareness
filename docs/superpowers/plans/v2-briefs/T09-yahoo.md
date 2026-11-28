# T09 — Yahoo quoteSummary per-symbol corporate data

Spec §6. Per-symbol earnings date (confirmed vs estimate), EPS/revenue estimate ranges, EPS history (actual vs
estimate), ex-dividend and dividend dates — for the watchlist and for symbols that have corporate events in the
window. Owner approved this unofficial public endpoint with the honest client.

## Files
- Create `src/awareness/markets/calendar/yahoo.py` with **`YahooCorporateCollector`**
- Create `tests/markets/v2/test_yahoo.py`, fixtures under `tests/markets/fixtures/v2/yahoo/`

## Source (verified 2026-11-28 with httpx, UA only)
1. Cookie: `GET https://fc.yahoo.com` (answers 404 but sets cookie `A3`) — keep the cookie jar.
2. Crumb: `GET https://query2.finance.yahoo.com/v1/test/getcrumb` → 11-char text. **Send only the User-Agent**
   (an `Accept: application/json` header makes it answer 406). Cache the crumb+cookie in memory for 6 h; on 401
   refresh once.
3. `GET https://query2.finance.yahoo.com/v10/finance/quoteSummary/<SYMBOL>?modules=calendarEvents,earnings,earningsHistory,summaryDetail&crumb=<crumb>`
   Fields: `calendarEvents.earnings.earningsDate[]` (`raw` epoch / `fmt`), `isEarningsDateEstimate`,
   `earningsCallDate`, `earningsAverage/Low/High`, `revenueAverage/Low/High`, `exDividendDate`, `dividendDate`;
   `earningsHistory.history[]` (`quarter`, `epsActual`, `epsEstimate`, `surprisePercent`, `period`);
   `summaryDetail.dividendRate`, `dividendYield`.
Use the browser UA profile (`settings.browser_user_agent`) — the bot UA is refused by this host (verify; if the bot
UA works, prefer it). Because the shared Fetcher has no cookie jar, use a dedicated `httpx.AsyncClient` inside the
collector (honest UA, `follow_redirects=True`, timeout 15 s) and pace ≥ 1 s between requests. A 401/403/429 that
persists after one crumb refresh stops the run (FetchError) — no workaround.

## API
```python
PROVIDER = "yahoo"
def yahoo_symbol(symbol: str) -> str          # "BRK-B" stays "BRK-B"; "THYAO.IS" stays; crypto/index symbols are skipped -> ""
def parse_quote_summary(payload: dict, *, symbol: str, fetched_at: datetime, url: str, today: date) -> list[CorpEvent]
class YahooCorporateCollector:
    name = "corp.yahoo"; interval_s = 6 * 3600; lock_group = "corp"
    async def run(self, ctx) -> CollectorResult
```
- Earnings event: `corp_event_id("earnings", symbol, date)` with date = first `earningsDate` (UTC date of `raw`);
  `status="confirmed"` when `isEarningsDateEstimate` is False, `"estimated"` when True; `fields`: `eps_estimate`
  (earningsAverage), `eps_estimate_low/high`, `revenue_estimate`, `revenue_estimate_low/high`, `date_confirmed`
  (bool), `earnings_call_at` (ISO, when present). Skip a date earlier than `today - 1` (stale; the THYAO.IS sample
  showed a past date) — note it.
- Past quarters from `earningsHistory`: one `"earnings"` event per quarter dated by the quarter's report date when
  available (if only the fiscal quarter end is available, do NOT invent a report date — store the history under
  the upcoming event's `fields["eps_history"]` instead: list of {period, quarter_end, eps_actual, eps_estimate,
  surprise_pct}).
- Dividend event: when `exDividendDate` ≥ today − 7: `corp_event_id("dividend", symbol, ex_date, "yahoo")`, type
  `"dividend"`, status `"confirmed"`, fields `ex_date`, `pay_date` (dividendDate), `annual_rate`, `yield`.
- Symbols per run: watchlist (`ctx.store.get_watchlist()`, equities only — skip BTC/ETH/SOL/SPY/QQQ-style ETFs are
  fine to include; crypto skipped) ∪ symbols of earnings events in the next 14 days with market cap ≥ $10B from
  the store (`store.query_corp(...)`, any provider) — cap 150 symbols per run, rotate the rest across runs (kv
  cursor `yahoo.cursor`).
- Store via `awareness.markets.calendar.corp_merge.upsert_merged`.

## Tests
Real fixtures for AAPL, MSFT, SAP.DE and THYAO.IS (save the four quoteSummary responses) → events and fields;
stale date skipped; collector with a fake client (crumb flow, one 401 then success, persistent 403 → FetchError).

## Live smoke (required)
Run once against a temporary store with the default watchlist; report each watchlist equity's next earnings date
+ confirmed flag + EPS estimate.
