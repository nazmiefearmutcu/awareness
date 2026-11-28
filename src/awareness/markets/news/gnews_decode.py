"""Decode Google News redirect links (``news.google.com/rss/articles/<id>?oc=5``) to publisher URLs.

Google News hides the publisher link behind a two-step page flow that a normal reader's browser performs:

1. ``GET https://news.google.com/rss/articles/<id>`` returns HTML with a ``c-wiz`` element carrying the
   ``data-n-a-sg`` signature and ``data-n-a-ts`` timestamp.
2. ``POST https://news.google.com/_/DotsSplashUi/data/batchexecute`` with those values returns the publisher URL.

The client is honest: it identifies itself with the service user agent, sends no spoofed Origin/Referer and no
browser impersonation. Refusals (403/429) pause the decoder; nothing is worked around.

Parsers (:func:`parse_signature`, :func:`build_batchexecute_form`, :func:`parse_batchexecute_response`) are pure.
Network happens only in :class:`GoogleNewsDecoder`, which never raises from :meth:`GoogleNewsDecoder.decode`.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import re
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("awareness.markets.gnews")

GNEWS_PREFIX = "https://news.google.com/rss/articles/"
BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
BATCH_RPC_ID = "Fbv4je"
BATCH_CONTENT_TYPE = "application/x-www-form-urlencoded;charset=UTF-8"
BATCH_PREFIX = ")]}'"
RESULT_MARKER = "garturlres"

KV_DECODED_PREFIX = "gnews.decoded:"
KV_PAUSED_UNTIL = "gnews.decoder_paused_until"
PAUSE_AFTER_FAILURES_S = 30 * 60
PAUSE_AFTER_REFUSAL_S = 6 * 3600
MAX_CONSECUTIVE_FAILURES = 3
REFUSAL_STATUSES = frozenset({403, 429})

_REDIRECT_RE = re.compile(
    r"^https?://news\.google\.com/(?:rss/)?(?:articles|read)/([A-Za-z0-9_\-]+)(?:[/?#].*)?$"
)
_CWIZ_TAG_RE = re.compile(r"<c-wiz\b[^>]*>", re.IGNORECASE)
_SIG_RE = re.compile(r'\bdata-n-a-sg="([^"]+)"')
_TS_RE = re.compile(r'\bdata-n-a-ts="([0-9]+)"')

OUTCOME_OK = "ok"
OUTCOME_CACHED_OK = "cached_ok"
OUTCOME_CACHED_FAIL = "cached_fail"
OUTCOME_FAILED = "failed"  # transient: transport error, 5xx, unexpected status (counts toward the pause)
OUTCOME_NO_URL = "no_url"  # provider gave a verifiable no-link answer (cached as permanent)
OUTCOME_UNRECOGNISED = (
    "unrecognised"  # 200 page or batch body we cannot classify (not cached, not a failure streak)
)
OUTCOME_REFUSED = "refused"  # 403/429: decoder paused
OUTCOME_PAUSED = "paused"  # decoder paused, no request sent
OUTCOME_NOT_GNEWS = "not_gnews"
_NETWORK_OUTCOMES = frozenset(
    {OUTCOME_OK, OUTCOME_FAILED, OUTCOME_NO_URL, OUTCOME_UNRECOGNISED, OUTCOME_REFUSED}
)

# Verdicts from classifying a batchexecute body.
_VERDICT_URL = "url"
_VERDICT_NO_LINK = "no_link"
_VERDICT_UNRECOGNISED = "unrecognised"
_PROVIDER_HOST = "news.google.com"


def article_id(url: str) -> str | None:
    """The Google News article id for ``rss/articles``, ``articles`` or ``read`` links, else ``None``."""
    if not isinstance(url, str):
        return None
    match = _REDIRECT_RE.match(url.strip())
    return match.group(1) if match else None


def is_gnews_redirect(url: str) -> bool:
    return article_id(url) is not None


def parse_signature(html: str) -> tuple[str, int] | None:
    """``(signature, timestamp)`` from the article page, or ``None`` when either attribute is absent."""
    if not isinstance(html, str) or "data-n-a-sg" not in html:
        return None
    for tag in _CWIZ_TAG_RE.findall(html):
        sig = _SIG_RE.search(tag)
        ts = _TS_RE.search(tag)
        if sig and ts:
            return html_lib.unescape(sig.group(1)), int(ts.group(1))
    # Fall back to the first occurrence anywhere in the document.
    sig = _SIG_RE.search(html)
    ts = _TS_RE.search(html)
    if sig and ts:
        return html_lib.unescape(sig.group(1)), int(ts.group(1))
    return None


def build_batchexecute_form(article_id: str, sig: str, ts: int) -> dict[str, str]:
    """Form body for the batchexecute ``Fbv4je`` call (``garturlreq``), exactly as the reader page sends it."""
    inner = [
        "garturlreq",
        [
            ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
            "X",
            "X",
            1,
            [1, 1, 1],
            1,
            1,
            None,
            0,
            0,
            None,
            0,
        ],
        article_id,
        int(ts),
        sig,
    ]
    payload = [[[BATCH_RPC_ID, json.dumps(inner), None, "generic"]]]
    return {"f.req": json.dumps(payload)}


def _valid_publisher_url(candidate: Any) -> str | None:
    if not isinstance(candidate, str):
        return None
    url = candidate.strip()
    if not url or any(ch.isspace() for ch in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.hostname.lower() == "news.google.com":
        return None
    return url


def parse_batchexecute_response(text: str) -> str | None:
    """Publisher URL from a batchexecute body (``)]}'`` prefix line, blank line, JSON), or ``None``."""
    verdict, publisher = batch_verdict(text)
    return publisher if verdict == _VERDICT_URL else None


def _batch_result(text: str) -> list[Any] | None:
    """The decoded ``Fbv4je`` result list of a batchexecute body, or ``None`` when the body is malformed."""
    if not isinstance(text, str) or not text.strip():
        return None
    head, sep, rest = text.partition("\n\n")
    body = rest if sep and head.lstrip().startswith(BATCH_PREFIX) else text
    try:
        arr = json.loads(body)
        if not isinstance(arr, list) or not arr or not isinstance(arr[0], list):
            return None
        if len(arr[0]) < 3 or arr[0][1] != BATCH_RPC_ID or not isinstance(arr[0][2], str):
            return None
        inner = json.loads(arr[0][2])
    except (ValueError, TypeError, IndexError, KeyError):
        return None
    if not isinstance(inner, list) or not inner or not isinstance(inner[0], str):
        return None
    return inner


def batch_verdict(text: str) -> tuple[str, str | None]:
    """Classify a batchexecute body.

    ``("url", publisher)`` for a usable publisher URL. ``("no_link", None)`` only when the body is a well-formed
    ``Fbv4je`` answer whose result is not the ``garturlres`` shape, i.e. the provider verifiably answered with no
    link (cacheable as permanent). ``("unrecognised", None)`` for everything else, including errors, which are
    never cached.
    """
    inner = _batch_result(text)
    if inner is None:
        return _VERDICT_UNRECOGNISED, None
    if inner[0] != RESULT_MARKER:
        return _VERDICT_NO_LINK, None
    publisher = _valid_publisher_url(inner[1]) if len(inner) >= 2 else None
    if publisher is None:
        return _VERDICT_UNRECOGNISED, None
    return _VERDICT_URL, publisher


class _Refused(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"refused with HTTP {status}")
        self.status = status


class _Transient(Exception):
    pass


def _check_status(response: httpx.Response) -> None:
    if response.status_code in REFUSAL_STATUSES:
        raise _Refused(response.status_code)
    if response.status_code >= 400:
        raise _Transient(f"HTTP {response.status_code}")


class GoogleNewsDecoder:
    """Decodes Google News redirects, one at a time, paced, cached in kv, pausing on refusals and failure streaks."""

    def __init__(
        self,
        *,
        user_agent: str,
        kv: Any | None = None,
        min_interval_s: float = 1.0,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._kv = kv
        self._user_agent = user_agent
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": user_agent}, follow_redirects=True, timeout=timeout_s
        )
        self._lock = asyncio.Lock()
        self._last_request_at: float | None = None
        self._memory_pause_until: datetime | None = None

    # ----- kv and pause helpers (kv errors never escape) -----

    def _kv_get(self, key: str) -> Any | None:
        if self._kv is None:
            return None
        try:
            return self._kv.kv_get(key)
        except Exception:
            return None

    def _kv_set(self, key: str, value: Any) -> None:
        if self._kv is None:
            return
        try:
            self._kv.kv_set(key, value)
        except Exception:
            log.warning("gnews kv write failed for %s", key)

    def _paused_until(self) -> datetime | None:
        now = datetime.now(UTC)
        candidates: list[datetime] = []
        if self._memory_pause_until is not None:
            candidates.append(self._memory_pause_until)
        raw = self._kv_get(KV_PAUSED_UNTIL)
        if isinstance(raw, str):
            try:
                stored = datetime.fromisoformat(raw)
            except ValueError:
                stored = None
            if stored is not None:
                candidates.append(stored if stored.tzinfo else stored.replace(tzinfo=UTC))
        live = [c for c in candidates if c > now]
        return max(live) if live else None

    def _pause(self, seconds: float) -> None:
        until = datetime.now(UTC) + timedelta(seconds=seconds)
        self._memory_pause_until = until
        self._kv_set(KV_PAUSED_UNTIL, until.isoformat())

    def _is_paused(self) -> bool:
        try:
            return self._paused_until() is not None
        except Exception:
            return True

    def _pause_after_failures(self, failures: int) -> None:
        self._pause(PAUSE_AFTER_FAILURES_S)
        log.warning("gnews decoder paused for 30m after %d consecutive failures", failures)

    # ----- network path -----

    async def _pace(self) -> None:
        if self._last_request_at is not None and self._min_interval_s > 0:
            wait = self._last_request_at + self._min_interval_s - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_request_at = time.monotonic()

    async def _fetch_publisher(self, aid: str) -> tuple[str, str | None]:
        headers = {"User-Agent": self._user_agent}
        page = await self._client.get(f"{GNEWS_PREFIX}{aid}", headers=headers)
        _check_status(page)
        if page.url.host != _PROVIDER_HOST:  # e.g. a consent interstitial the redirect chain landed on
            return _VERDICT_UNRECOGNISED, None
        parsed = parse_signature(page.text)
        if parsed is None:  # 200 without the article signature: not verifiably the article page
            return _VERDICT_UNRECOGNISED, None
        sig, ts = parsed
        form = build_batchexecute_form(aid, sig, ts)
        response = await self._client.post(
            BATCH_URL, data=form, headers={**headers, "Content-Type": BATCH_CONTENT_TYPE}
        )
        _check_status(response)
        return batch_verdict(response.text)

    async def _decode(self, url: str) -> tuple[str | None, str]:
        aid = article_id(url)
        if aid is None:
            return None, OUTCOME_NOT_GNEWS
        key = f"{KV_DECODED_PREFIX}{aid}"
        cached_outcome = self._cached_outcome(key)
        if cached_outcome is not None:
            return cached_outcome
        if self._paused_until() is not None:
            return None, OUTCOME_PAUSED
        async with self._lock:
            # Re-check after waiting: another decode may have stored an answer or set a pause meanwhile.
            cached_outcome = self._cached_outcome(key)
            if cached_outcome is not None:
                return cached_outcome
            if self._paused_until() is not None:
                return None, OUTCOME_PAUSED
            await self._pace()
            return await self._fetch_and_store(aid, key)

    def _cached_outcome(self, key: str) -> tuple[str | None, str] | None:
        cached = self._kv_get(key)
        if not isinstance(cached, str):
            return None
        return (cached, OUTCOME_CACHED_OK) if cached else (None, OUTCOME_CACHED_FAIL)

    async def _fetch_and_store(self, aid: str, key: str) -> tuple[str | None, str]:
        try:
            verdict, publisher = await self._fetch_publisher(aid)
        except _Refused as exc:
            self._pause(PAUSE_AFTER_REFUSAL_S)
            log.warning("gnews decoder paused for 6h: %s", exc)
            return None, OUTCOME_REFUSED
        except (_Transient, httpx.HTTPError) as exc:
            log.info("gnews decode transient failure for %s: %s", aid, exc)
            return None, OUTCOME_FAILED
        if verdict == _VERDICT_URL and publisher is not None:
            self._kv_set(key, publisher)
            return publisher, OUTCOME_OK
        if verdict == _VERDICT_NO_LINK:
            self._kv_set(key, "")  # permanent: the provider verifiably answered with no link for this id
            return None, OUTCOME_NO_URL
        # Unrecognised page or body: never cached, retried on the next decode.
        log.info("gnews decode unrecognised response for %s", aid)
        return None, OUTCOME_UNRECOGNISED

    # ----- public API -----

    async def decode(self, url: str) -> str | None:
        """Publisher URL for one Google News redirect, or ``None``. Never raises."""
        try:
            publisher, _ = await self._decode(url)
            return publisher
        except Exception:
            log.exception("gnews decode crashed")
            return None

    async def decode_many(self, urls: Iterable[str], *, limit: int = 40) -> dict[str, str]:
        """Decode up to ``limit`` redirect URLs sequentially. Cache hits are free; only network attempts count.

        Returns ``{original_url: publisher_url}`` for the successes. Stops early after three consecutive failures
        (and pauses the decoder for 30 minutes), or when the decoder is paused (returns what it has so far).
        """
        result: dict[str, str] = {}
        if self._is_paused():
            return result
        seen: set[str] = set()
        attempts = 0
        consecutive_failures = 0
        for raw in urls:
            if attempts >= limit:
                break
            if not isinstance(raw, str) or raw in seen or not is_gnews_redirect(raw):
                continue
            seen.add(raw)
            try:
                publisher, outcome = await self._decode(raw)
            except Exception:
                log.exception("gnews decode crashed")
                publisher, outcome = None, OUTCOME_FAILED
            if publisher is not None:
                result[raw] = publisher
            if outcome in (OUTCOME_PAUSED, OUTCOME_REFUSED):
                break
            if outcome in _NETWORK_OUTCOMES:
                attempts += 1
            if outcome in (
                OUTCOME_OK,
                OUTCOME_NO_URL,
            ):  # verifiable provider answers: the transport is healthy
                consecutive_failures = 0
            elif outcome == OUTCOME_FAILED:  # only transport errors and 5xx count toward the pause
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    self._pause_after_failures(consecutive_failures)
                    break
        return result

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
