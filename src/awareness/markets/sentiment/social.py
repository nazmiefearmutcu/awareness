"""Per-symbol social sentiment and Wikipedia attention (spec v2 §7.3).

Indicators (stored as :class:`IndicatorPoint`):

* ``social.wsb:<TICKER>`` - Tradestie r/wallstreetbets daily ``sentiment_score`` (keyless). One row per ticker
  per day, stamped at 00:00 UTC of the day the list refers to. Meta: ``comments``, ``sentiment``.
* ``social.stocktwits:<SYMBOL>`` - share of bullish messages among the 30 most recent StockTwits messages
  (``bull / (bull + bear)``, None below 5 sided messages). Stamped at ``fetched_at`` floored to the hour.
  Meta: ``bullish``, ``bearish``, ``messages``, ``window_hours``, ``rate_per_hour``.
* ``attention.wiki:<SYMBOL>`` - daily English Wikipedia pageviews of the mapped article (keyless REST API).

StockTwits is an honest-client source only: a refusal (401/403/429) or a Cloudflare challenge stops the
run and is recorded as a failure. There is no workaround (no other UA, no cookies, no impersonation).

UNVERIFIED: no real StockTwits JSON stream has been captured (the only capture is the 403 Cloudflare challenge
page). The ``entities.sentiment.basic`` mapping and the ``created_at`` format (ISO-8601 only) are assumptions
taken from the public API shape and are NOT checked against provider data. Until a real payload is captured, the
StockTwits part is BLOCKED, not complete.

Parsers are pure functions. Network only happens in the collectors, which let :class:`FetchError`
propagate when a provider refuses or fails completely, and never invent a value.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import yaml

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import REFUSAL_STATUSES, FetchError, FetchResult, HostCoolingDown
from awareness.markets.models import IndicatorPoint, ProviderRef

if TYPE_CHECKING:
    from collections.abc import Iterable

log = logging.getLogger("awareness.markets.social")

# ── tradestie (WSB) ───────────────────────────────────────────────────────
TRADESTIE_URL = "https://tradestie.com/api/v1/apps/reddit"
TRADESTIE_PROVIDER = "sent.tradestie"
TRADESTIE_BACKFILL_DAYS = 30
TRADESTIE_DAY_KEY = "social.tradestie.wsb.{day}"  # kv: set once that day's dated list is stored
TRADESTIE_ATTEMPTS_KEY = "social.tradestie.wsb.attempts.{day}"  # kv: failed attempts on that day
TRADESTIE_MAX_ATTEMPTS = 3  # a day that keeps failing (non-refusal) is given up after this many tries
TRADESTIE_AGREE_MIN = 0.9  # share of live rows that must match the dated list of the same day
TRADESTIE_PACE_S = 3.1  # anonymous tier: 20 requests per minute

# ── StockTwits ────────────────────────────────────────────────────────────
STOCKTWITS_URL = "https://api.stocktwits.com/api/2/streams/symbol/{stream}.json"
STOCKTWITS_PROVIDER = "sent.stocktwits"
STOCKTWITS_CRYPTO = ("BTC", "ETH", "SOL")  # StockTwits crypto convention: <BASE>.X
STOCKTWITS_CAP = 40  # symbols per run
STOCKTWITS_PACE_S = 2.0  # at most one request per two seconds
STOCKTWITS_WINDOW = 30  # most recent messages considered
STOCKTWITS_MIN_SIDED = 5  # bullish + bearish messages needed for a bull share

# ── Wikipedia attention ───────────────────────────────────────────────────
WIKI_URL = (
    "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/"
    "{title}/daily/{start}/{end}"
)
WIKI_PROVIDER = "sent.wiki_attention"
WIKI_BACKFILL_DAYS = 120
WIKI_RECENT_DAYS = 7
WIKI_TITLES_PATH = Path(__file__).resolve().parents[1] / "data" / "wiki_titles.yaml"

# Cloudflare interstitial markers (a challenge page served with HTML, sometimes with status 200).
CHALLENGE_MARKERS = ("just a moment...", "cf-chl", "challenge-platform", "cf_chl_opt")
CHALLENGE_STATUSES = {403, 429}

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}(-[A-Z])?$")


# ── shared helpers ────────────────────────────────────────────────────────


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _decode(res: FetchResult, url: str) -> Any:
    """Decode a JSON body; a non-JSON 200 response is a provider failure."""
    try:
        return res.json()
    except ValueError as exc:
        raise FetchError(url, res.status, f"non-JSON body: {res.text[:120]!r}") from exc


def is_challenge(result: FetchResult) -> bool:
    """True when the response is a refusal or a bot challenge: the run must stop, not retry.

    Covers ``cf-mitigated: challenge``, status 403/429, and an HTML interstitial body.
    """
    headers = {str(k).lower(): str(v) for k, v in (result.headers or {}).items()}
    if headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    if result.status in CHALLENGE_STATUSES:
        return True
    if "text/html" in headers.get("content-type", "").lower():
        head = result.text[:4000].lower()
        return any(marker in head for marker in CHALLENGE_MARKERS)
    return False


class ChallengeError(FetchError):
    """A bot challenge or refusal page: the run stops, the host is never retried with another identity."""


def _stop_run(exc: FetchError) -> bool:
    """A challenge, refusal, cooldown or transport failure ends the run; other per-symbol errors do not."""
    if isinstance(exc, ChallengeError | HostCoolingDown):
        return True
    return exc.status is None or exc.status in REFUSAL_STATUSES | CHALLENGE_STATUSES


def social_universe(watchlist: Iterable[str]) -> list[str]:
    """Watchlist equities (plain or share-class symbols) plus the crypto bases, de-duplicated in order."""
    out: list[str] = []
    for raw in [*watchlist, *STOCKTWITS_CRYPTO]:
        symbol = str(raw).strip().upper()
        if _SYMBOL_RE.match(symbol) and symbol not in out:
            out.append(symbol)
    return out


def stream_symbol(base: str) -> str:
    """StockTwits stream id: crypto bases use the ``.X`` suffix, equities are used as they are."""
    return f"{base}.X" if base in STOCKTWITS_CRYPTO else base


@cache
def load_wiki_titles(path: Path = WIKI_TITLES_PATH) -> dict[str, str]:
    """``symbol -> Wikipedia article title`` from ``data/wiki_titles.yaml``."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    titles: dict[str, str] = {}
    for symbol, title in raw.items():
        if title:
            titles[str(symbol).strip().upper()] = str(title).strip()
    return titles


# ── tradestie ─────────────────────────────────────────────────────────────


def parse_tradestie(payload: Any, *, day: date, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    """Rows of the Tradestie WSB list for ``day``. Rows without a usable score or ticker are skipped."""
    if not isinstance(payload, list):
        raise ValueError("tradestie payload is not a list")
    ts = _day_start(day)
    source = ProviderRef(provider=TRADESTIE_PROVIDER, url=url, fetched_at=fetched_at)
    seen: set[str] = set()
    points: list[IndicatorPoint] = []
    for row in payload:
        if not isinstance(row, dict) or not isinstance(row.get("ticker"), str):
            continue
        symbol = row["ticker"].strip().upper().replace(".", "-")
        if not _SYMBOL_RE.match(symbol) or symbol in seen:
            continue
        score = _finite(row.get("sentiment_score"))
        if score is None:
            continue
        seen.add(symbol)
        sentiment = row.get("sentiment") if row.get("sentiment") in ("Bullish", "Bearish") else None
        meta: dict[str, Any] = {}
        comments = row.get("no_of_comments")
        if isinstance(comments, int) and not isinstance(comments, bool):
            meta["comments"] = comments
        if sentiment is not None:
            meta["sentiment"] = sentiment
        points.append(
            IndicatorPoint(
                indicator=f"social.wsb:{symbol}",
                ts=ts,
                value=score,
                label=sentiment,
                meta=meta,
                source=source,
            )
        )
    return points


def lists_agree(live: Any, dated: Any) -> bool:
    """True when the live list is the dated (``?date=``) list of the same day.

    The live endpoint states no date. Its rows are accepted as one given day's list only when at least
    ``TRADESTIE_AGREE_MIN`` of them appear in that day's dated list with the same score and comment count.
    Checked against the real API on 2026-11-29: the live list matched ``?date=2026-11-28`` (49 of 50 rows)
    and did not match 2026-11-26 or 2026-11-27.
    """
    if not isinstance(live, list) or not isinstance(dated, list):
        return False
    live_rows = [r for r in live if isinstance(r, dict) and isinstance(r.get("ticker"), str)]
    if not live_rows:
        return False
    dated_by_ticker = {
        r["ticker"]: r for r in dated if isinstance(r, dict) and isinstance(r.get("ticker"), str)
    }
    same = 0
    for row in live_rows:
        other = dated_by_ticker.get(row["ticker"])
        if (
            other is not None
            and other.get("sentiment_score") == row.get("sentiment_score")
            and other.get("no_of_comments") == row.get("no_of_comments")
        ):
            same += 1
    return same >= TRADESTIE_AGREE_MIN * len(live_rows)


def _tradestie_day_key(day: date) -> str:
    return TRADESTIE_DAY_KEY.format(day=day.isoformat())


class TradestieCollector:
    """Reddit WSB sentiment.

    * The live list describes the most recent completed UTC day. Each run fetches that day's dated list and
      stores it. The live rows themselves are never stored: the dated list is the only source for that day, so
      a live row cannot overwrite a dated row with live provenance. :func:`lists_agree` only reports whether the
      live list is that same day's list.
    * Earlier days (30 of them) are fetched once each. A day is marked complete under
      ``social.tradestie.wsb.<day>`` and is never requested again. A non-refusal failure counts as an attempt,
      and a day is given up after ``TRADESTIE_MAX_ATTEMPTS``. A refusal or rate limit stops the backfill
      without counting as an attempt.
    """

    name = "sent.tradestie"
    interval_s = 21600
    lock_group: str | None = None
    pace_s: float = TRADESTIE_PACE_S

    async def _dated(self, ctx: CollectorContext, day: date) -> tuple[FetchResult, Any]:
        if self.pace_s:
            await asyncio.sleep(self.pace_s)
        res = await ctx.http.get(TRADESTIE_URL, profile="bot", params={"date": day.isoformat()})
        return res, _decode(res, f"{TRADESTIE_URL}?date={day.isoformat()}")

    @staticmethod
    def _store_day(ctx: CollectorContext, day: date, res: FetchResult, payload: Any) -> int:
        rows = parse_tradestie(
            payload, day=day, fetched_at=res.fetched_at, url=f"{TRADESTIE_URL}?date={day.isoformat()}"
        )
        count = ctx.store.upsert_indicator_points(rows)
        ctx.store.kv_set(_tradestie_day_key(day), res.fetched_at.astimezone(UTC).isoformat())
        ctx.store.kv_set(TRADESTIE_ATTEMPTS_KEY.format(day=day.isoformat()), 0)
        return count

    @staticmethod
    def _record_attempt(ctx: CollectorContext, day: date, notes: list[str]) -> None:
        key = TRADESTIE_ATTEMPTS_KEY.format(day=day.isoformat())
        try:
            count = int(ctx.store.kv_get(key) or 0) + 1
        except (TypeError, ValueError):
            count = 1
        ctx.store.kv_set(key, count)
        if count >= TRADESTIE_MAX_ATTEMPTS:
            notes.append(f"backfill {day.isoformat()}: given up after {count} failed attempts")

    async def _verify_live(
        self, ctx: CollectorContext, live_payload: list[Any], candidate: date, notes: list[str]
    ) -> int:
        """Store the candidate day's dated list. Live rows are not stored; a mismatch is only noted."""
        try:
            res, dated_payload = await self._dated(ctx, candidate)
        except FetchError as exc:
            if _stop_run(exc):
                raise
            notes.append(f"verify {candidate.isoformat()}: {exc}")
            return 0
        total = 0
        try:
            total += self._store_day(ctx, candidate, res, dated_payload)
        except ValueError as exc:
            notes.append(f"verify {candidate.isoformat()}: {exc}")
        if not lists_agree(live_payload, dated_payload):
            notes.append(f"live list does not match ?date={candidate.isoformat()}: its rows are not used")
        return total

    async def _backfill(self, ctx: CollectorContext, today: date, notes: list[str]) -> int:
        """Fetch the earlier days that are not complete yet, stopping at the first refusal or rate limit."""
        total = 0
        for offset in range(2, TRADESTIE_BACKFILL_DAYS + 1):
            past = today - timedelta(days=offset)
            if ctx.store.kv_get(_tradestie_day_key(past)):
                continue
            try:
                count = int(ctx.store.kv_get(TRADESTIE_ATTEMPTS_KEY.format(day=past.isoformat())) or 0)
            except (TypeError, ValueError):
                count = 0
            if count >= TRADESTIE_MAX_ATTEMPTS:
                continue
            try:
                res, payload = await self._dated(ctx, past)
                total += self._store_day(ctx, past, res, payload)
            except FetchError as exc:
                notes.append(f"backfill {past.isoformat()}: {exc}")
                if _stop_run(exc):
                    break
                self._record_attempt(ctx, past, notes)
            except ValueError as exc:
                notes.append(f"backfill {past.isoformat()}: {exc}")
                self._record_attempt(ctx, past, notes)
        return total

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        notes: list[str] = []
        live = await ctx.http.get(TRADESTIE_URL, profile="bot")
        live_payload = _decode(live, TRADESTIE_URL)
        if not isinstance(live_payload, list):
            raise FetchError(TRADESTIE_URL, live.status, "tradestie payload is not a list")
        today = live.fetched_at.astimezone(UTC).date()
        total = await self._verify_live(ctx, live_payload, today - timedelta(days=1), notes)
        total += await self._backfill(ctx, today, notes)
        return CollectorResult(items=total, notes=notes)


# ── StockTwits ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StockTwitsSummary:
    messages: int
    bullish: int
    bearish: int
    bull_share: float | None
    window_hours: float | None
    rate_per_hour: float | None


def _parse_message_time(raw: Any) -> datetime | None:
    """ISO-8601 ``created_at`` to aware UTC. UNVERIFIED against a captured StockTwits payload (see module docstring)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def summarize_stocktwits(payload: Any) -> StockTwitsSummary:
    """Bull share, message count and message rate over the 30 most recent messages of one stream."""
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
        raise ValueError("stocktwits payload has no messages list")
    window = [m for m in payload["messages"][:STOCKTWITS_WINDOW] if isinstance(m, dict)]
    bullish = bearish = 0
    times: list[datetime] = []
    for message in window:
        entities = message.get("entities")
        sentiment = entities.get("sentiment") if isinstance(entities, dict) else None
        basic = sentiment.get("basic") if isinstance(sentiment, dict) else None
        if basic == "Bullish":
            bullish += 1
        elif basic == "Bearish":
            bearish += 1
        moment = _parse_message_time(message.get("created_at"))
        if moment is not None:
            times.append(moment)
    sided = bullish + bearish
    bull_share = round(bullish / sided, 4) if sided >= STOCKTWITS_MIN_SIDED else None
    window_hours = None
    rate = None
    if len(times) >= 2:
        span = (max(times) - min(times)).total_seconds() / 3600
        if span > 0:
            window_hours = round(span, 3)
            rate = round(len(window) / span, 3)
    return StockTwitsSummary(
        messages=len(window),
        bullish=bullish,
        bearish=bearish,
        bull_share=bull_share,
        window_hours=window_hours,
        rate_per_hour=rate,
    )


def parse_stocktwits(payload: Any, *, symbol: str, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    """One ``social.stocktwits:<symbol>`` point, or none when there are too few sided messages."""
    summary = summarize_stocktwits(payload)
    if summary.bull_share is None:
        return []
    stamp = fetched_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return [
        IndicatorPoint(
            indicator=f"social.stocktwits:{symbol}",
            ts=stamp,
            value=summary.bull_share,
            meta={
                "bullish": summary.bullish,
                "bearish": summary.bearish,
                "messages": summary.messages,
                "window_hours": summary.window_hours,
                "rate_per_hour": summary.rate_per_hour,
            },
            source=ProviderRef(provider=STOCKTWITS_PROVIDER, url=url, fetched_at=fetched_at),
        )
    ]


class StockTwitsCollector:
    """Bull share per symbol, honest client, one request per two seconds, at most 40 symbols per run."""

    name = "sent.stocktwits"
    interval_s = 3600
    lock_group: str | None = None
    pace_s: float = STOCKTWITS_PACE_S

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        symbols = social_universe(ctx.store.get_watchlist() or list(ctx.settings.watchlist))[:STOCKTWITS_CAP]
        points: list[IndicatorPoint] = []
        notes: list[str] = []
        answered = 0
        for index, symbol in enumerate(symbols):
            if index and self.pace_s:
                await asyncio.sleep(self.pace_s)
            url = STOCKTWITS_URL.format(stream=stream_symbol(symbol))
            try:
                res = await ctx.http.get(url, profile="bot")
                if is_challenge(res):
                    raise ChallengeError(url, res.status, "StockTwits refused or challenged the request")
                rows = parse_stocktwits(_decode(res, url), symbol=symbol, fetched_at=res.fetched_at, url=url)
            except FetchError as exc:
                if _stop_run(exc):
                    ctx.store.upsert_indicator_points(points)
                    raise
                notes.append(f"{symbol}: {exc}")
                continue
            except ValueError as exc:
                notes.append(f"{symbol}: {exc}")
                continue
            answered += 1
            if not rows:
                notes.append(f"{symbol}: fewer than {STOCKTWITS_MIN_SIDED} sided messages, no bull share")
            points.extend(rows)
        if symbols and answered == 0:
            raise FetchError(
                STOCKTWITS_URL.format(stream="*"), None, "no StockTwits stream answered: " + "; ".join(notes)
            )
        return CollectorResult(items=ctx.store.upsert_indicator_points(points), notes=notes)


# ── Wikipedia attention ───────────────────────────────────────────────────


def parse_pageviews(payload: Any, *, symbol: str, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    """Daily pageview rows as ``attention.wiki:<symbol>`` points stamped at 00:00 UTC of each day."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("pageviews payload has no items list")
    source = ProviderRef(provider=WIKI_PROVIDER, url=url, fetched_at=fetched_at)
    seen: set[datetime] = set()
    points: list[IndicatorPoint] = []
    for item in payload["items"]:
        if not isinstance(item, dict):
            continue
        stamp = item.get("timestamp")
        views = item.get("views")
        if not isinstance(stamp, str) or len(stamp) < 8 or not stamp[:8].isdigit():
            continue
        if isinstance(views, bool) or not isinstance(views, int) or views < 0:
            continue
        try:
            ts = datetime.strptime(stamp[:8], "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            continue
        if ts in seen:
            continue
        seen.add(ts)
        meta = {"article": item.get("article")} if isinstance(item.get("article"), str) else {}
        points.append(
            IndicatorPoint(
                indicator=f"attention.wiki:{symbol}",
                ts=ts,
                value=float(views),
                meta=meta,
                source=source,
            )
        )
    return points


class WikipediaAttentionCollector:
    """Daily English Wikipedia pageviews for the mapped watchlist symbols.

    Not pre-registered in the scheduler: the integrator registers it.
    """

    name = "sent.wiki_attention"
    interval_s = 43200
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        titles = load_wiki_titles()
        symbols = [
            s
            for s in social_universe(ctx.store.get_watchlist() or list(ctx.settings.watchlist))
            if s in titles
        ]
        today = ctx.now().astimezone(UTC).date()
        end = today - timedelta(days=1)  # today's count is still incomplete
        points: list[IndicatorPoint] = []
        notes: list[str] = []
        answered = 0
        for symbol in symbols:
            last = ctx.store.latest_indicator(f"attention.wiki:{symbol}")
            stale = last is None or last.ts.astimezone(UTC).date() < end - timedelta(days=WIKI_RECENT_DAYS)
            start = end - timedelta(days=(WIKI_BACKFILL_DAYS if stale else WIKI_RECENT_DAYS) - 1)
            url = WIKI_URL.format(
                title=quote(titles[symbol], safe=""),
                start=start.strftime("%Y%m%d"),
                end=end.strftime("%Y%m%d"),
            )
            try:
                res = await ctx.http.get(url, profile="bot")
                if is_challenge(res):
                    raise ChallengeError(url, res.status, "Wikimedia refused or challenged the request")
                points.extend(
                    parse_pageviews(_decode(res, url), symbol=symbol, fetched_at=res.fetched_at, url=url)
                )
            except FetchError as exc:
                if _stop_run(exc):
                    ctx.store.upsert_indicator_points(points)
                    raise
                notes.append(f"{symbol}: {exc}")
                continue
            except ValueError as exc:
                notes.append(f"{symbol}: {exc}")
                continue
            answered += 1
        if symbols and answered == 0:
            raise FetchError(
                WIKI_URL.format(title="*", start="", end=""),
                None,
                "no pageviews answered: " + "; ".join(notes),
            )
        return CollectorResult(items=ctx.store.upsert_indicator_points(points), notes=notes)


__all__ = [
    "StockTwitsCollector",
    "StockTwitsSummary",
    "TradestieCollector",
    "WikipediaAttentionCollector",
    "is_challenge",
    "load_wiki_titles",
    "parse_pageviews",
    "parse_stocktwits",
    "parse_tradestie",
    "social_universe",
    "stream_symbol",
    "summarize_stocktwits",
]
