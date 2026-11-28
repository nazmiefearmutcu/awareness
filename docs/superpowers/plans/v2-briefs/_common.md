# Common rules for every v2 task (read before your brief)

Project: `awareness.markets` — the data backbone (news, calendars, sentiment) of the showme trade terminal.
Spec: `docs/superpowers/specs/2026-11-29-markets-v2-design.md` (binding). You implement ONE task, in YOUR git
worktree (your current working directory). Base branch: `feat/markets-v2`.

## Environment
- Python: `C:/Users/Kullanıcı/awareness/.venv/Scripts/python.exe` (3.12). Always run Python with the worktree's
  sources first on the path. In Bash: `PYTHONPATH=src "<python>" ...`; in PowerShell: `$env:PYTHONPATH='src'; & "<python>" ...`.
  Without it you would import the OTHER checkout's code.
- Tests: `PYTHONPATH=src "<python>" -m pytest tests/markets/v2/test_<name>.py -q -p no:cacheprovider`.
- Lint: `"<python>" -m ruff check <your files>` and `"<python>" -m ruff format <your files>` (line length 120).
- Available libraries (do NOT add dependencies): httpx, feedparser, lxml, trafilatura, numpy, torch,
  transformers, tokenizers, pydantic, python-dateutil, pyyaml, xxhash, exchange_calendars.

## Source policy (binding, owner ruling)
- Honest client only: use `ctx.http` (the shared `Fetcher`) with `profile="bot"` unless your brief says `browser`.
- NEVER: TLS impersonation (curl_cffi etc.), spoofed `Origin`/`Referer` headers, captcha / bot-wall / Cloudflare
  workarounds, shelling out to curl to look like a browser. If a source refuses (401/403/429 or a challenge page),
  record it as a failure; the Fetcher's HostGuard puts the host into cooldown. Report it; do not work around it.
- Respect each source's documented limits; keep request counts low (the brief gives cadence and caps).

## Contracts you must follow
- Records: `awareness.markets.models` (`EconEvent`, `CorpEvent`, `IndicatorPoint`, `ProviderRef`, …). Every record
  carries `ProviderRef(provider=<provider id>, url=<url fetched>, fetched_at=<FetchResult.fetched_at>)`.
- Nothing is invented: unknown → `None` / absent. Never pad, never guess a value or a date.
- Parsers are pure functions (decoded payload + `fetched_at` [+ url] → records). Network only in collectors.
- Collector shape (see `src/awareness/markets/collectors/base.py`): a class with `name` (provider health id, e.g.
  `"econ.mql5"`), `interval_s`, `lock_group`, `async def run(self, ctx) -> CollectorResult`. Raise
  `awareness.markets.http.FetchError` (or let it propagate) when the provider fails completely, so health records
  it; partial failures go into `CollectorResult.notes`. Optional `@classmethod enabled(cls, settings) -> bool` makes
  the scheduler skip the collector (used for optional API keys).
- Store (`src/awareness/markets/store.py`): `upsert_indicator_points`, `query_indicator(indicator, since=, until=)`,
  `latest_indicator`, `latest_by_prefix`, `upsert_econ_events`, `query_econ`, `get_corp`, `query_corp`,
  `kv_get`/`kv_set`/`kv_prefix`, `get_watchlist`. Economic events are merged through
  `awareness.markets.calendar.economic.store_merge(ctx, incoming, start, end, now)`; corporate events through
  `awareness.markets.calendar.corp_merge.upsert_merged(store, events)` using ids from
  `awareness.markets.calendar.corporate.corp_event_id(type, symbol, date)`.
- Symbols: upper-case; share classes with `-` (`BRK-B`); BIST as `CODE.IS`.
- Timestamps: timezone-aware UTC.
- The collector class names and module paths are pre-registered in `scheduler.V2_FACTORIES` — use EXACTLY the
  names given in your brief. Route modules are pre-registered in `routes.ROUTE_MODULES`; a route module defines
  `def register(router, api) -> None` and uses `api.envelope(data, providers=[...], notes=[...])`.

## Fixtures and tests
- Capture REAL payloads once with a small throwaway script using the honest client (httpx with
  `MarketsSettings().bot_user_agent`, or the browser UA only where your brief says so). Save them under
  `tests/markets/fixtures/v2/<provider>/`. Trim very large payloads (keep < 300 KB) by cutting rows, never by
  editing values. Never hand-write fixture content that pretends to be provider data. Put the throwaway script
  outside the repo (or delete it); do not commit it.
- Tests live in `tests/markets/v2/test_<name>.py`, never touch the network (use fixtures + a fake fetcher object
  with an async `get(url, **kw)` returning `awareness.markets.http.FetchResult`), and cover: field mapping on the
  real fixture, edge cases (missing/blank values, malformed rows), the collector `run` with a fake ctx
  (`CollectorContext(settings=MarketsSettings(data_dir=tmp_path/"m", autostart_runner=False, sentiment_backend="lexicon"), store=MarketsStore(tmp_path/"m.sqlite"), http=<fake>, registry=None)`).
- Do not modify existing tests or existing source files unless your brief lists them under "May modify".

## Finish
1. All your tests pass; ruff check is clean on your files.
2. If your brief asks for a live smoke check, run it once (one real collector run against a temporary store) and
   put the numbers in your report.
3. Commit ONLY your files: `git add <files>`; `git commit -m "feat(markets-v2): <short task title>" -m "<what/why>" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`.
   No push, no merge, no rebase, no branch switching.
4. Write your report (Markdown) to the report path given in your dispatch: files, public functions with
   signatures, provider ids / indicator ids, how each field maps, test summary, live smoke numbers, anything you
   could not verify (mark UNVERIFIED), concerns.
5. Return ONLY: `STATUS: DONE|DONE_WITH_CONCERNS|BLOCKED|NEEDS_CONTEXT`, the commit hash, one test-summary line,
   and concerns (one line each).
- You never dispatch subagents.
