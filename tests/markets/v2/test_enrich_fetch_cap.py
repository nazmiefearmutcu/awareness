"""Transport-level proof that fetch_meta_summary bounds the network read (no network: MockTransport)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from awareness.markets.config import MarketsSettings
from awareness.markets.http import Fetcher
from awareness.markets.news.enrich import fetch_meta_summary

UA = "AwarenessMarkets-test/1.0"
TITLE = "Regulators propose stablecoin reserve rules"
CHUNK = 16_384
META = (
    '<meta property="og:description" content="Regulators on Tuesday proposed new rules for stablecoin '
    'reserves, a move that would reshape how issuers hold short-term government debt."/>'
)


class CountingStream(httpx.AsyncByteStream):
    """Streams chunks and records how many bytes the client actually pulled from it."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.yielded += len(chunk)
            yield chunk


def _html_chunks(body: bytes) -> list[bytes]:
    return [body[i : i + CHUNK] for i in range(0, len(body), CHUNK)]


def _fetcher(handler: Any, tmp_path: Any) -> Fetcher:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")

    async def _no_sleep(_: float) -> None:
        return None

    return Fetcher(
        settings,
        transport=httpx.MockTransport(handler),
        sleep=_no_sleep,
        host_intervals={"example.com": 0.0},
    )


@pytest.mark.asyncio
async def test_oversized_page_is_not_fully_downloaded(tmp_path: Any) -> None:
    # Meta sits after 2 MB of comment: the cap must stop the read before it is reached.
    body = b"<html><head><title>T</title></head><body><!--" + b"x" * 2_000_000 + b"-->" + META.encode() + b"</body>"
    stream = CountingStream(_html_chunks(body))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=stream)

    fetcher = _fetcher(handler, tmp_path)
    try:
        summary = await fetch_meta_summary(fetcher, "https://example.com/a", title=TITLE, user_agent=UA)
    finally:
        await fetcher.aclose()
    assert summary is None
    assert stream.yielded <= 600_000 + CHUNK
    assert stream.yielded < len(body)


@pytest.mark.asyncio
async def test_small_page_is_read_completely_and_summarised(tmp_path: Any) -> None:
    body = f"<html><head>{META}</head><body>article</body></html>".encode()
    stream = CountingStream(_html_chunks(body))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=stream)

    fetcher = _fetcher(handler, tmp_path)
    try:
        summary = await fetch_meta_summary(fetcher, "https://example.com/a", title=TITLE, user_agent=UA)
    finally:
        await fetcher.aclose()
    assert summary is not None
    assert summary.startswith("Regulators on Tuesday proposed")
    assert stream.yielded == len(body)


@pytest.mark.asyncio
async def test_fetcher_get_without_max_bytes_reads_whole_body(tmp_path: Any) -> None:
    payload = b"a" * 100_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=payload)

    fetcher = _fetcher(handler, tmp_path)
    try:
        result = await fetcher.get("https://example.com/plain", profile="bot", max_retries=0)
    finally:
        await fetcher.aclose()
    assert result.content == payload


@pytest.mark.asyncio
async def test_fetcher_get_with_max_bytes_caps_content(tmp_path: Any) -> None:
    payload = b"b" * 100_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=payload)

    fetcher = _fetcher(handler, tmp_path)
    try:
        result = await fetcher.get("https://example.com/plain", profile="bot", max_retries=0, max_bytes=1_000)
    finally:
        await fetcher.aclose()
    assert result.content == payload[:1_000]
    assert result.status == 200
    assert result.final_url == "https://example.com/plain"
