# social fixtures (T16)

Captured 2026-11-29 with the bot UA (AwarenessMarkets/0.3) via httpx, unmodified.

- tradestie_reddit_live.json: GET /api/v1/apps/reddit (no date), 50 rows.
- tradestie_reddit_2026-11-26.json: same endpoint with ?date=2026-11-26, 50 rows.
- stocktwits_aapl_challenge_403.html: GET api.stocktwits.com/api/2/streams/symbol/AAPL.json answered
  HTTP 403 with cf-mitigated: challenge (Cloudflare interstitial). No workaround was attempted.
  No real StockTwits JSON stream could be captured.
- wiki_pageviews_apple_daily.json: Wikimedia pageviews per-article, Apple_Inc., 2026-11-01..2026-11-28, 27 items.
- tradestie_reddit_2026-11-28.json: GET /api/v1/apps/reddit?date=2026-11-28 (bot UA), 50 rows, captured 2026-11-29.
  The live list (no date) matches this dated list: 49 of its 50 rows have the same sentiment_score and comments.
  It does not match ?date=2026-11-26 (0 of 50 with the same values) or ?date=2026-11-27 (0 of 22 common tickers).
  So the live endpoint describes the previous UTC day, not the day it is fetched on. The collector verifies this on
  every run (awareness.markets.sentiment.social.lists_agree) before it stamps live rows.
