# T19 — IPO pipeline from SEC filings (S-1/F-1 filed, 424B priced, RW withdrawn)

Spec §6 and audit finding company-calendar-6: the IPO calendar is empty since Nasdaq refuses this client; SEC
EDGAR is a keyless primary source for the pipeline stages.

## Files
- Create `src/awareness/markets/calendar/sec_ipo.py` with collector **`SecIpoCollector`** (not pre-registered; the
  integrator registers it — mention it in the report)
- Create `tests/markets/v2/test_sec_ipo.py`, fixtures under `tests/markets/fixtures/v2/sec_ipo/`
- Do NOT modify `calendar/filings.py` (another task owns it); you may import constants from it.

## Source (keyless, SEC fair access: `profile="sec"`)
EDGAR daily form index: `https://www.sec.gov/Archives/edgar/daily-index/<YYYY>/QTR<q>/form.<YYYYMMDD>.idx` (verified
200, fixed-width text: Form Type, Company Name, CIK, Date Filed, File Name). Weekends/holidays → 403/404 = no file
(use `guard_scope="sec-daily-index"`; not a failure).

## Stages
- `filed`: forms `S-1`, `F-1` (first registration); amendments `S-1/A`, `F-1/A` update the same deal (keep the latest
  amendment date in fields).
- `priced`: `424B4` (final prospectus) and `424B1` for a CIK that has an S-1/F-1 in the last 365 days (otherwise it
  is a non-IPO offering — skip). `424B3` is NOT pricing for IPOs — ignore.
- `withdrawn`: `RW` for a CIK with a pending S-1/F-1.
- Exclude obvious non-operating issuers by name patterns (`Trust`, `Fund`, `ETF`, `Acquisition Corp` — SPACs keep
  them but mark `fields.spac=True` instead of excluding when the name ends with `Acquisition Corp` / `Acquisition
  Corporation`).
- Event: `CorpEvent(id=corp_event_id("ipo", None, filed_date, f"cik:{cik}"), type="ipo", symbol=<ticker if the SEC
  ticker reference knows the CIK, else None>, company=<name>, date=<stage date>, status="filed"|"priced"|"withdrawn",
  fields={"cik", "form", "filing_url", "amended_at", "spac"}, sources=[ProviderRef(provider="sec", …)])`. Use ONE id
  per deal (keyed by CIK and first filing date, stored in kv `sec_ipo.deal:<cik>` so later stages update the same
  event) and `corp_merge.upsert_merged`.
- Collector `name="corp.sec_ipo"`, `interval_s=6*3600`, `lock_group="corp"`: process each business day from the
  last processed date (kv `sec_ipo.last_day`) to today; first run backfills 120 days (sequential, ~85 requests;
  if that is too many for one run, cap at 30 days per run and continue next run).

## Tests
Real fixtures: 2–3 daily index files trimmed to header + relevant rows (S-1, F-1, 424B4 for the same CIK if you can
find one, RW, some unrelated forms). Stage transitions for a deal across days; SPAC flag; non-IPO 424B4 skipped;
holiday file handling; collector with a fake fetcher.

## Live smoke (required)
Run once (30-day backfill) on a temp store; report counts by status and 5 example deals.
