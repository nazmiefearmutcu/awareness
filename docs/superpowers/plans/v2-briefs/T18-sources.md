# T18 — News source registry update

Spec §4.7 plus audit findings news-quality-6/9: add verified primary and quality sources, remove dead ones, fix
profiles. The registry is `src/awareness/markets/data/publishers.yaml` (allowlist: publishers, tiers, kinds, feeds).

## Files
- May modify: `src/awareness/markets/data/publishers.yaml`, `tests/markets/test_publishers_yaml.py` (only to update
  counts/expectations that change because of this task).
- Create `tests/markets/v2/test_sources_v2.py`

## Changes (verify EVERY added or changed feed URL live with the bot UA first — and with the browser UA when you
set `profile: browser`; a feed qualifies only with ≥ 3 items and a newest item ≤ 7 days old)
Add (publisher id / feed id / URL / categories / tier / kind):
- federal_reserve: `fed.monetary` https://www.federalreserve.gov/feeds/press_monetary.xml [central_bank, rates];
  `fed.bcreg` https://www.federalreserve.gov/feeds/press_bcreg.xml [regulation, banks].
- bank_of_england: `boe.speeches` https://www.bankofengland.co.uk/rss/speeches [central_bank].
- new publisher `us_census` (Census Bureau, census.gov, tier 1, official, US): `census.indicators`
  https://www.census.gov/economic-indicators/indicator.xml [economy]; `census.news`
  https://www.census.gov/newsroom/press-releases.xml [economy].
- new publisher `eia` (U.S. Energy Information Administration, eia.gov, tier 1, official, US): `eia.today`
  https://www.eia.gov/rss/todayinenergy.xml [energy, commodities].
- cnbc: `cnbc.markets_alt` https://www.cnbc.com/id/10001147/device/rss/rss.html (verify exact URL) [markets].
- ft: `ft.companies` https://www.ft.com/companies?format=rss [business, markets] (paywalled publisher already).
- bloomberg: `bloomberg.politics` https://feeds.bloomberg.com/politics/news.rss [geopolitics].
- wsj (Dow Jones): replace the stale `feeds.a.dj.com` feeds with `https://feeds.content.dowjones.io/public/rss/RSSMarketsMain`
  and, if they verify on the same host, `RSSWorldNews`, `WSJcomUSBusiness`, `RSSWSJD` (tech). Remove any WSJ feed
  that does not verify.
- new publisher `foreks` (Foreks, foreks.com, tier 3, financial_press, TR, languages [tr]): `foreks.news`
  https://www.foreks.com/rss [markets, economy] — check paywall: if article pages are paywalled set `paywalled: true`.
- the_block: set `fetch_fulltext: true` (its articles are not paywalled — verify one article page returns the body).
Fix:
- `treasury.news`: add `profile: browser` (bot UA times out; browser UA verified 200 3/3).
- Disable (remove the feed entries, keep the publisher as a Google-News-only allowlisted origin with `feeds: []`):
  reddit.* (429/404 under polite pacing), nasdaq.markets (403), marketwatch.marketpulse and marketwatch.realtime
  (stale since 2025), hurriyet.ekonomi and ntv.ekonomi if still stale (> 7 days) when you check.
- Keep existing tiers unless a fact in this brief says otherwise. Update the header comment's verification date
  to 2026-11-29 for the feeds you verified.

## Tests (`tests/markets/v2/test_sources_v2.py`)
Registry loads; every feed id unique; new publishers present with the stated tier/kind; no feed URL on
`feeds.a.dj.com`; no reddit feeds; treasury.news has profile browser; the_block fetch_fulltext true. Run the
existing `tests/markets/test_publishers_yaml.py` and adjust only the counts that this change legitimately alters.

## Report
A table of every feed you touched: URL, bot status/items/newest, browser status (when relevant), decision.
