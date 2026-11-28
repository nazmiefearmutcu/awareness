# Awareness Markets v2 — implementation plan

Spec: `docs/superpowers/specs/2026-11-29-markets-v2-design.md`. Execution: subagent-driven development
(implementer + task reviewer per task, file-disjoint tasks in parallel git worktrees, integration by the
orchestrator), then a whole-branch review and the live acceptance gate.

## Wave 0 — foundations (orchestrator, done: 3b4a37e)
HostGuard cooldowns; v2 model fields; embeddings table; optional keys and ML settings; pluggable routes
(`routes.ROUTE_MODULES`) and collectors (`scheduler.V2_FACTORIES`, `enabled(settings)`); corporate
merge-on-write (`calendar/corp_merge.py`); econ provider ranks and the `actual_unavailable` status.

## Wave 1 — independent modules (parallel; one worktree per task under `C:\Users\Kullanıcı\awareness-wt\v2-tNN`)
Briefs in `docs/superpowers/plans/v2-briefs/` (read `_common.md` first).

| Task | Module(s) | Provider / health id |
| --- | --- | --- |
| T01 | `ml/embed.py`, `ml/heads.py` | — |
| T02 | `news/gnews_decode.py` | — |
| T03 | `news/enrich.py` | — |
| T04 | `news/origin.py`, `data/origin_rules.yaml` | — |
| T05 | `calendar/mql5.py` | `econ.mql5` |
| T06 | `calendar/official_us.py`, `data/us_series.yaml` | `econ.census`, `econ.us_actuals` |
| T07 | `calendar/kalshi.py`, `routes/expectations.py` | `econ.kalshi` |
| T08 | `calendar/zacks.py` | `corp.zacks` |
| T09 | `calendar/yahoo.py` | `corp.yahoo` |
| T10 | `calendar/sec_earnings.py`, `routes/earnings.py` | `corp.sec_earnings` |
| T11 | `calendar/keyed.py` | `corp.alphavantage`, `corp.finnhub` |
| T12 | `sentiment/options.py` | `sent.cboe_options` |
| T13 | `sentiment/macro_risk.py` | `sent.macro_risk` |
| T14 | `sentiment/positioning.py`, `data/cot_markets.yaml` | `sent.cftc_cot`, `sent.finra_shvol` |
| T15 | `sentiment/crypto_derivs.py` | `sent.crypto_derivs` |
| T16 | `sentiment/social.py`, `data/wiki_titles.yaml` | `sent.tradestie`, `sent.stocktwits`, `sent.wiki_attention` |
| T17 | `sentiment/insider.py` | `sent.insider_form4` |
| T18 | `data/publishers.yaml` | feeds |
| T19 | `calendar/sec_ipo.py` | `corp.sec_ipo` |
| L1 | labelled headlines (relevance + sentiment) per `data/models/relevance_rubric.md` | — |

## Wave 2 — integration (orchestrator, sequential on `feat/markets-v2`)
- I1 econ: `calendar/econ_reconcile.py` (EconReconcileCollector: targeted refresh, `actual_unavailable` after 48 h,
  observance filter, `surprise_z`, `consensus_source`), econ endpoint updates.
- I2 corp: `calendar/corp_reconcile.py` (CorpReconcileCollector: ±3-day collapse, `date_conflict`, past
  scheduled → reported/unconfirmed), corporate endpoint fields; register T16 Wikipedia and T19 collectors.
- I3 sentiment: `sentiment/composite.py`, `routes/regime.py`, `routes/positioning.py`, `sentiment/symbol_card.py`,
  `routes/symbol.py`, `/sentiment/social` per-symbol polarity, symbol normalisation (THYAO ≡ THYAO.IS),
  entity-sentiment fallback from item sentiment for title mentions.
- I4 news: train `relevance_head` and `sentiment_head` from L1 on T01; `news/relevance.py`;
  `news/semantic_cluster.py`; quality gate v2 (substance contract, learned caps, syndication/auto-generated caps,
  negative-veto fix, SEO/listicle/paid-advice rules, round-up on summary, Outlook/Check → analysis,
  calendar_entry reject); pipeline wiring (gnews decode, meta/lead summaries, origin, relevance, multilingual
  sentiment, ingest dedup, story sources); API fields (`substance`, `summary_source`, `display_summary`,
  `relevance`, `origin_publisher`, story `sources`); NLP_VERSION bump → re-enrichment of the stored window.
- I5 ops: `routes/status.py`, health hygiene (prune unknown provider rows, feed partial success).
- I6 `scripts/acceptance_live.py`; docs (`docs/markets.md`, CHANGELOG).

## Wave 3 — verification and delivery
Full test suite; whole-branch review; deploy v2 to the live service (DB backup first); warm-up; live acceptance
gate until green; endpoint schemas to the parallel session; UI design (Claude Design) for news/calendar/sentiment.
