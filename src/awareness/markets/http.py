"""HTTP layer for collectors: UA profiles, per-host pacing, retries, conditional GET.

Collectors call :meth:`Fetcher.get`. Transient failures (timeouts, connection
errors, 429, 5xx) are retried with exponential backoff and jitter, honouring
``Retry-After``. A final failure raises :class:`FetchError` — collectors let it
propagate so the scheduler records provider health. ``conditional=True`` stores
ETag / Last-Modified validators in the store's kv table and returns a
``status == 304`` result with empty content when nothing changed.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx

from awareness.markets.config import MarketsSettings

Profile = Literal["bot", "browser", "sec"]

# Minimum seconds between requests to the same host (politeness / provider limits).
DEFAULT_HOST_INTERVALS: dict[str, float] = {
    "api.gdeltproject.org": 6.0,
    "www.sec.gov": 0.25,
    "data.sec.gov": 0.25,
    "efts.sec.gov": 0.25,
    "api.nasdaq.com": 0.8,
    "www.reddit.com": 8.0,
    "news.google.com": 2.0,
    "apewisdom.io": 1.0,
    "production.dataviz.cnn.io": 2.0,
    "date.nager.at": 0.3,
    "www.kap.org.tr": 1.0,
}
DEFAULT_INTERVAL = 0.4
MAX_TOTAL_RETRY_WAIT = 45.0  # seconds a single request may spend sleeping between retries
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 524}


class KVStore(Protocol):
    def kv_get(self, key: str) -> Any | None: ...
    def kv_set(self, key: str, value: Any) -> None: ...


class FetchError(Exception):
    def __init__(self, url: str, status: int | None, message: str) -> None:
        super().__init__(f"{status or 'ERR'} {url}: {message}")
        self.url = url
        self.status = status
        self.message = message


class HostCoolingDown(FetchError):
    """The host refused this client recently; no request is sent until the cooldown ends.

    Raised instead of retrying with a different identity: a refusal (401/403 repeated, or 429 past
    the retry budget) is respected, never worked around.
    """

    def __init__(self, url: str, host: str, until: datetime, reason: str) -> None:
        super().__init__(url, None, f"host {host} is cooling down until {until.isoformat()} ({reason})")
        self.host = host
        self.until = until
        self.reason = reason


# HostGuard: per-host refusal tracking (2026-11-29, spec v2 §3).
GUARD_KEY_PREFIX = "http.blocked:"
REFUSAL_STATUSES = {401, 403}
REFUSALS_BEFORE_COOLDOWN = 3  # consecutive refusals from one host (any URL) before it cools down
REFUSAL_COOLDOWN_S = 6 * 3600
RATE_LIMIT_COOLDOWN_S = 30 * 60


def guard_key(host: str, scope: str | None = None) -> str:
    """kv key for a host's cooldown; ``scope`` separates e.g. article-page fetches from feed polls."""
    return f"{GUARD_KEY_PREFIX}{host}" + (f"|{scope}" if scope else "")


def cooling_hosts(kv: KVStore | None, now: datetime | None = None) -> dict[str, dict[str, str]]:
    """Hosts currently cooling down: ``{host: {"until": iso, "reason": str}}`` (needs a kv with ``kv_prefix``)."""
    if kv is None or not hasattr(kv, "kv_prefix"):
        return {}
    moment = now or datetime.now(UTC)
    out: dict[str, dict[str, str]] = {}
    for key, value in kv.kv_prefix(GUARD_KEY_PREFIX).items():  # type: ignore[attr-defined]
        if not isinstance(value, dict):
            continue
        try:
            until = datetime.fromisoformat(str(value.get("until")))
        except ValueError:
            continue
        if until > moment:
            out[key[len(GUARD_KEY_PREFIX):]] = {"until": until.isoformat(), "reason": str(value.get("reason", ""))}
    return out


@dataclass
class FetchResult:
    url: str
    status: int
    content: bytes
    headers: Mapping[str, str]
    fetched_at: datetime
    elapsed_ms: int = 0
    not_modified: bool = False
    final_url: str | None = None
    _text: str | None = field(default=None, repr=False)

    @property
    def text(self) -> str:
        if self._text is None:
            charset = "utf-8"
            ctype = self.headers.get("content-type", "") if self.headers else ""
            if "charset=" in ctype.lower():
                charset = ctype.lower().split("charset=", 1)[1].split(";")[0].strip().strip("\"'") or "utf-8"
            try:
                self._text = self.content.decode(charset, errors="replace")
            except LookupError:
                self._text = self.content.decode("utf-8", errors="replace")
            if self._text.startswith("\ufeff"):
                self._text = self._text[1:]
        return self._text

    def json(self) -> Any:
        return json.loads(self.text)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


class Fetcher:
    """Shared async HTTP client with politeness and conditional requests."""

    def __init__(
        self,
        settings: MarketsSettings,
        kv: KVStore | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        host_intervals: Mapping[str, float] | None = None,
        sleep: Any = asyncio.sleep,
        backoff_base: float = 1.0,
    ) -> None:
        self.settings = settings
        self.kv = kv
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout_s, connect=min(10.0, settings.http_timeout_s)),
            follow_redirects=True,
            transport=transport,
            headers={"Accept-Encoding": "gzip, deflate"},
        )
        self._host_intervals = dict(DEFAULT_HOST_INTERVALS)
        if host_intervals:
            self._host_intervals.update(host_intervals)
        self._host_next: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._sleep = sleep
        self._backoff_base = backoff_base
        self._refusals: dict[str, int] = {}

    # ── HostGuard ─────────────────────────────────────────────────────────

    def _check_guard(self, host: str, url: str, scope: str | None = None) -> None:
        if self.kv is None or not host:
            return
        raw = self.kv.kv_get(guard_key(host, scope))
        if not isinstance(raw, dict):
            return
        try:
            until = datetime.fromisoformat(str(raw.get("until")))
        except ValueError:
            return
        if datetime.now(UTC) < until:
            raise HostCoolingDown(url, host, until, str(raw.get("reason", "refused")))

    def _cool(self, host: str, seconds: float, reason: str, scope: str | None = None) -> datetime:
        until = datetime.now(UTC) + timedelta(seconds=seconds)
        if self.kv is not None and host:
            self.kv.kv_set(guard_key(host, scope), {"until": until.isoformat(), "reason": reason})
        return until

    def _note_status(self, host: str, status: int, scope: str | None = None) -> None:
        key = guard_key(host, scope)
        if status in REFUSAL_STATUSES:
            count = self._refusals.get(key, 0) + 1
            self._refusals[key] = count
            if count >= REFUSALS_BEFORE_COOLDOWN:
                self._refusals[key] = 0
                self._cool(host, REFUSAL_COOLDOWN_S, f"{count} consecutive {status} refusals", scope)
        elif 200 <= status < 400:
            self._refusals.pop(key, None)

    def _headers(self, profile: Profile, extra: Mapping[str, str] | None) -> dict[str, str]:
        if profile == "browser":
            headers = {
                "User-Agent": self.settings.browser_user_agent,
                "Accept": "application/json, text/plain, application/xml, text/html, */*",
                "Accept-Language": "en-US,en;q=0.9",
            }
        elif profile == "sec":
            headers = {"User-Agent": self.settings.sec_user_agent, "Accept": "*/*"}
        else:
            headers = {"User-Agent": self.settings.bot_user_agent, "Accept": "*/*"}
        if extra:
            headers.update(extra)
        return headers

    async def _pace(self, host: str) -> None:
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            interval = self._host_intervals.get(host, DEFAULT_INTERVAL)
            now = time.monotonic()
            wait = self._host_next.get(host, 0.0) - now
            if wait > 0:
                await self._sleep(wait)
            self._host_next[host] = time.monotonic() + interval

    async def get(
        self,
        url: str,
        *,
        profile: Profile = "bot",
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        conditional: bool = False,
        max_retries: int = 3,
        timeout: float | None = None,
        guard_scope: str | None = None,
        max_bytes: int | None = None,
    ) -> FetchResult:
        """GET with pacing, retries and HostGuard. ``guard_scope`` keeps refusals of one kind of request
        (e.g. ``"article"`` page fetches) from cooling down the host's other requests (its feeds).
        ``max_bytes`` caps how much of the body is read from the wire: the stream is closed once that many
        decoded bytes have arrived, so an oversized page is never fully downloaded."""
        return await self._request(
            "GET",
            url,
            profile=profile,
            params=params,
            headers=headers,
            conditional=conditional,
            max_retries=max_retries,
            timeout=timeout,
            guard_scope=guard_scope,
            max_bytes=max_bytes,
        )

    async def post_json(
        self,
        url: str,
        *,
        json_body: Any,
        profile: Profile = "bot",
        headers: Mapping[str, str] | None = None,
        max_retries: int = 3,
        timeout: float | None = None,
        guard_scope: str | None = None,
    ) -> FetchResult:
        """POST a JSON body (a query-style endpoint). Same pacing and retry policy as :meth:`get`.

        Never conditional: there is no validator cache for a POST.
        """
        return await self._request(
            "POST",
            url,
            profile=profile,
            headers=headers,
            max_retries=max_retries,
            timeout=timeout,
            json_body=json_body,
            guard_scope=guard_scope,
        )

    async def _request(  # noqa: PLR0912 - one linear retry loop
        self,
        method: str,
        url: str,
        *,
        profile: Profile,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        conditional: bool = False,
        max_retries: int = 3,
        timeout: float | None = None,
        json_body: Any = None,
        guard_scope: str | None = None,
        max_bytes: int | None = None,
    ) -> FetchResult:
        host = urlsplit(url).hostname or ""
        self._check_guard(host, url, guard_scope)
        req_headers = self._headers(profile, headers)
        cache_key = f"http.validators:{url}" + (f"?{sorted(params.items())}" if params else "")
        if conditional and self.kv is not None:
            validators = self.kv.kv_get(cache_key) or {}
            if validators.get("etag"):
                req_headers["If-None-Match"] = validators["etag"]
            if validators.get("last_modified"):
                req_headers["If-Modified-Since"] = validators["last_modified"]
        last_error: str = "unknown error"
        last_status: int | None = None
        waited = 0.0
        for attempt in range(max_retries + 1):
            await self._pace(host)
            started = time.perf_counter()
            try:
                response = await self._send(
                    method,
                    url,
                    params=params,
                    headers=req_headers,
                    json_body=json_body,
                    timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
                    max_bytes=max_bytes,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:300]
                last_status = None
                if attempt < max_retries:
                    await self._sleep(self._backoff(attempt, None))
                    continue
                raise FetchError(url, None, last_error) from exc
            elapsed = int((time.perf_counter() - started) * 1000)
            fetched_at = datetime.now(UTC)
            self._note_status(host, response.status_code, guard_scope)
            if response.status_code == 304:
                return FetchResult(
                    url=url,
                    status=304,
                    content=b"",
                    headers=dict(response.headers),
                    fetched_at=fetched_at,
                    elapsed_ms=elapsed,
                    not_modified=True,
                    final_url=str(response.url),
                )
            if 200 <= response.status_code < 300:
                if conditional and self.kv is not None:
                    validators = {
                        "etag": response.headers.get("etag"),
                        "last_modified": response.headers.get("last-modified"),
                    }
                    if validators["etag"] or validators["last_modified"]:
                        self.kv.kv_set(cache_key, validators)
                return FetchResult(
                    url=url,
                    status=response.status_code,
                    content=response.content,
                    headers=dict(response.headers),
                    fetched_at=fetched_at,
                    elapsed_ms=elapsed,
                    final_url=str(response.url),
                )
            last_status = response.status_code
            last_error = response.text[:200].replace("\n", " ") if response.content else response.reason_phrase
            if response.status_code in RETRY_STATUSES and attempt < max_retries:
                delay = self._backoff(attempt, response.headers.get("retry-after"))
                if waited + delay > MAX_TOTAL_RETRY_WAIT:
                    if response.status_code == 429:
                        self._cool(host, self._rate_limit_cooldown(response.headers.get("retry-after")), "429 rate limited", guard_scope)
                    raise FetchError(url, last_status, f"{last_error} (gave up: retry budget exhausted)")
                waited += delay
                await self._sleep(delay)
                continue
            if response.status_code == 429:
                self._cool(host, self._rate_limit_cooldown(response.headers.get("retry-after")), "429 rate limited", guard_scope)
            raise FetchError(url, last_status, last_error)
        raise FetchError(url, last_status, last_error)  # pragma: no cover - loop always returns/raises

    async def _send(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str],
        json_body: Any,
        timeout: Any,
        max_bytes: int | None,
    ) -> httpx.Response:
        """One HTTP exchange. Without ``max_bytes`` the body is read whole; with it, the body is streamed and
        the connection is closed as soon as ``max_bytes`` decoded bytes have arrived."""
        if max_bytes is None:
            return await self._client.request(
                method, url, params=params, headers=headers, json=json_body, timeout=timeout
            )
        request = self._client.build_request(
            method, url, params=params, headers=headers, json=json_body, timeout=timeout
        )
        response = await self._client.send(request, stream=True)
        buffer = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                room = max_bytes - len(buffer)
                buffer.extend(chunk[:room])
                if len(buffer) >= max_bytes:
                    break
        finally:
            await response.aclose()
        # The body is already decoded, so the encoding headers must not be applied a second time.
        kept = [
            (key, value)
            for key, value in response.headers.multi_items()
            if key.lower() not in {"content-encoding", "content-length", "transfer-encoding"}
        ]
        return httpx.Response(
            response.status_code,
            headers=kept,
            content=bytes(buffer),
            request=response.request,
        )

    @staticmethod
    def _rate_limit_cooldown(retry_after: str | None) -> float:
        hinted = _retry_after_seconds(retry_after)
        return max(60.0, min(hinted, 6 * 3600.0)) if hinted is not None else float(RATE_LIMIT_COOLDOWN_S)

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        hinted = _retry_after_seconds(retry_after)
        if hinted is not None:
            return min(hinted, 60.0)
        return min(self._backoff_base * (2**attempt) + random.uniform(0, self._backoff_base), 30.0)  # noqa: S311

    async def aclose(self) -> None:
        await self._client.aclose()
