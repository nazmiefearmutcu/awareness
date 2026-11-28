# T17 — Insider transactions (SEC Form 4)

Spec §7.3 (insider section): net insider buying/selling per symbol over 90 days, from primary SEC filings.

## Files
- Create `src/awareness/markets/sentiment/insider.py` with **`InsiderForm4Collector`**
- Create `tests/markets/v2/test_insider.py`, fixtures under `tests/markets/fixtures/v2/insider/`

## Sources (keyless; SEC fair access: `profile="sec"` (declared UA), ≤ 5 req/s)
- Per company: `https://data.sec.gov/submissions/CIK<10-digit>.json` → `filings.recent` rows with `form == "4"`
  (and "4/A"), `accessionNumber`, `filingDate`, `primaryDocument`.
- Each Form 4 XML: `https://www.sec.gov/Archives/edgar/data/<cik>/<accession without dashes>/<primaryDocument>` —
  the primary document is often an XSL-rendered HTML path like `xslF345X05/form4.xml`; the raw XML is the same
  file name without the `xslF345X0N/` prefix (verify on real filings). Parse `nonDerivativeTable/nonDerivativeTransaction`:
  `transactionDate/value`, `transactionCoding/transactionCode` (P = open-market purchase, S = open-market sale;
  ignore A/M/F/G/etc. for the open-market signal but count them in meta), `transactionAmounts/transactionShares/value`,
  `transactionPricePerShare/value`, `transactionAcquiredDisposedCode/value`; `reportingOwner/reportingOwnerId/rptOwnerName`,
  `reportingOwnerRelationship` (isDirector, isOfficer, officerTitle, isTenPercentOwner).
- Ticker/CIK: `awareness.markets.ref.sec_tickers.load_issuers(settings.ref_dir)` + `ticker_to_issuer` (read-only).

## Output
- Indicator `insider.tx:<SYMBOL>` — one point per (symbol, transaction date) aggregating that day's open-market
  transactions: value = net shares (P − S), meta {buy_shares, sell_shares, buy_value_usd, sell_value_usd,
  filings: [accession…], insiders: [{name, role}], other_codes: {code: count}}; ts = transaction date 00:00 UTC.
  Provider `"sec"`.
- Pure aggregation helper for the symbol card: `def insider_summary(points: list[IndicatorPoint], *, days: int = 90)
  -> dict` → {net_shares, buy_value_usd, sell_value_usd, buyers, sellers, transactions, last_date}.

## Collector
`name="sent.insider_form4"`, `interval_s=6*3600`, `lock_group=None`. Scope: watchlist equities ∪ symbols with
earnings in [today−30, today+30] and market cap ≥ $20B (from stored corp events `fields`) — cap 40 companies per
run (rotate with kv cursor `insider.cursor`); per company only Form 4 filings newer than the last processed
accession (kv `insider.last:<cik>`) and at most 25 per run; first run looks back 180 days.

## Tests
Real fixtures: one submissions JSON (trimmed to 60 recent filings), 3 Form 4 XMLs (a purchase, a sale, an
award/option exercise). Parsing, P/S netting, ignoring non-open-market codes, role extraction, the XSL path
handling, aggregation helper, collector with a fake fetcher, incremental accession tracking.

## Live smoke (required)
Run once for the default watchlist on a temp store; report 90-day net insider shares/value per symbol.
