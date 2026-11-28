"""Google News redirect decoding: pure parsers on real captured payloads, and the decoder with a fake transport."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from awareness.markets.news.gnews_decode import (
    BATCH_URL,
    GNEWS_PREFIX,
    KV_DECODED_PREFIX,
    KV_PAUSED_UNTIL,
    GoogleNewsDecoder,
    article_id,
    build_batchexecute_form,
    is_gnews_redirect,
    parse_batchexecute_response,
    parse_signature,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "gnews"
UA = "awareness-test/1.0 (+bot)"

AID_0 = "CBMi7AFBVV95cUxNdGdSaFB3Nks4ODJLWnB0VU1FS01XZkp3NG1tVFNiX2EyeUE5VVM3eEw4R2l2TXN5SVZ5TXhvS3JHWkV3MXlCQVhFeWpLRTRtY2hLYVY0RDgwQWR1TTBvc0s3VFVfN2NDSmRXRTQ2d2pRU2JnX0R6ckhUU2lJYTJGSEtSOE5ZeEhhME5KTy12Z2hRYl8tVjZWOTNHRHlCMWNvRW1PMUZNTDBDYkQ5c056Y28yWm55VmNxMXVMNWhBTGNzU2VsM093Wk1XeWdWZFpRLWlxZXlSS1NFR1B6dy1FcnFoZDI1MGpvNXIzcQ"
AID_1 = "CBMi1gFBVV95cUxPOEdRbmNKVkU0Mm1WQTR5SEVYaDBfTUR1NDJVd0Vha25tQ1JNY3RyWXlJYnN4M1NsMFhLelliTG9zQURfNmxtejV0b21Dd2d6X09naE4yUk13Q2VVTzdIUTFBOGVXTzF4dUZzVUs0QUtTZkxfMHlsVDl0M3RZYTRxTjJTTGJLX3B2U1cyMzducWVWSHRNc3VPTGt3UjZRYmpjV0hGNTRCNHhaeDVDMHdrbHh4azlzS05MLUxxWHBIQ3prV2JtV18xN0xMbDhMeWM3cUxBZEJR"
SIG_0, TS_0 = "AdwtSYMzYo9cegJjEOuHZiJzn16M", 1795902459
SIG_1, TS_1 = "AdwtSYOEemIRW8I4tMmTllBmfFfe", 1795902462
PUB_0 = (
    "https://www.theglobeandmail.com/investing/markets/stocks/NVDA/pressreleases/9045507/"
    "if-a-bear-market-is-coming-this-is-warren-buffetts-time-tested-strategy/"
)
PUB_1 = (
    "https://www.coindesk.com/business/2026/11/28/"
    "latvia-s-central-bank-pushes-back-on-bitcoin-reserve-plans-takes-cautious-line-on-tokenization"
)


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeKV:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def kv_get(self, key: str) -> Any | None:
        return self.data.get(key)

    def kv_set(self, key: str, value: Any) -> None:
        self.data[key] = value


def _url(aid: str) -> str:
    return f"{GNEWS_PREFIX}{aid}?oc=5"


# ---------- URL helpers ----------


@pytest.mark.parametrize(
    "url",
    [
        f"https://news.google.com/rss/articles/{AID_0}?oc=5",
        "https://news.google.com/articles/ABC_def-123",
        "https://news.google.com/read/ABC_def-123",
        "http://news.google.com/rss/articles/XYZ",
    ],
)
def test_redirect_forms_are_recognised(url: str) -> None:
    assert is_gnews_redirect(url)
    assert article_id(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://www.reuters.com/markets/article-1",
        "https://news.google.com/topstories",
        "https://news.google.com/rss/search?q=nvidia",
        "https://evilnews.google.com.example.org/rss/articles/abc",
        None,
    ],
)
def test_non_redirects_are_rejected(url: Any) -> None:
    assert not is_gnews_redirect(url)
    assert article_id(url) is None


def test_article_id_strips_query() -> None:
    assert article_id(f"https://news.google.com/rss/articles/{AID_0}?oc=5") == AID_0


# ---------- parsers on real payloads ----------


def test_parse_signature_on_real_fixture_0() -> None:
    assert parse_signature(_read("article_0_cwiz.html")) == (SIG_0, TS_0)


def test_parse_signature_on_real_fixture_1() -> None:
    assert parse_signature(_read("article_1_cwiz.html")) == (SIG_1, TS_1)


@pytest.mark.parametrize(
    "html", ["", "<html><body>consent wall</body></html>", "<c-wiz data-n-a-sg='x'></c-wiz>", None]
)
def test_parse_signature_missing_returns_none(html: Any) -> None:
    assert parse_signature(html) is None


def test_build_form_exact_structure() -> None:
    form = build_batchexecute_form(AID_0, SIG_0, TS_0)
    assert list(form) == ["f.req"]
    outer = json.loads(form["f.req"])
    assert len(outer) == 1 and len(outer[0]) == 1 and len(outer[0][0]) == 4
    rpc, inner_raw, none_slot, generic = outer[0][0]
    assert rpc == "Fbv4je"
    assert none_slot is None
    assert generic == "generic"
    inner = json.loads(inner_raw)
    assert inner[0] == "garturlreq"
    assert inner[1] == [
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
    ]
    assert inner[2] == AID_0
    assert inner[3] == TS_0 and isinstance(inner[3], int)
    assert inner[4] == SIG_0


def test_parse_batchexecute_fixture_0() -> None:
    assert parse_batchexecute_response(_read("batchexecute_0.txt")) == PUB_0


def test_parse_batchexecute_fixture_1() -> None:
    assert parse_batchexecute_response(_read("batchexecute_1.txt")) == PUB_1


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n",
        "<html>error</html>",
        ")]}'\n\n[]",
        ")]}'\n\n{not json",
        ')]}\'\n\n[["wrb.fr","OtherRpc","[\\"garturlres\\",\\"https://a.example/x\\",1]"]]',
        ')]}\'\n\n[["wrb.fr","Fbv4je","[\\"something_else\\",\\"https://a.example/x\\",1]"]]',
        ')]}\'\n\n[["wrb.fr","Fbv4je",null]]',
        ')]}\'\n\n[["wrb.fr","Fbv4je","not json"]]',
    ],
)
def test_garbage_batch_responses_return_none(text: str) -> None:
    assert parse_batchexecute_response(text) is None


@pytest.mark.parametrize(
    "target",
    [
        "https://news.google.com/rss/articles/other",
        "ftp://files.example.org/a",
        "javascript:alert(1)",
        "not a url",
        "",
    ],
)
def test_batch_response_rejects_bad_targets(target: str) -> None:
    body = ')]}\'\n\n[["wrb.fr","Fbv4je","[\\"garturlres\\",\\"' + target + '\\",1]"]]'
    assert parse_batchexecute_response(body) is None


# ---------- decoder with a fake transport (no network) ----------


def _ok_handler(calls: list[httpx.Request]):
    pages = {AID_0: _read("article_0_cwiz.html"), AID_1: _read("article_1_cwiz.html")}
    batches = {AID_0: _read("batchexecute_0.txt"), AID_1: _read("batchexecute_1.txt")}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            aid = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, text=pages[aid], headers={"content-type": "text/html; charset=utf-8"})
        form = httpx.QueryParams(request.content.decode())  # urlencoded body
        outer = json.loads(form["f.req"])
        inner = json.loads(outer[0][0][1])
        return httpx.Response(200, text=batches[inner[2]])

    return handler


def _decoder(handler, kv: FakeKV | None = None, **kw: Any) -> GoogleNewsDecoder:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return GoogleNewsDecoder(
        user_agent=UA, kv=kv, min_interval_s=kw.pop("min_interval_s", 0.0), client=client, **kw
    )


def test_decode_success_uses_honest_ua_and_batch_flow() -> None:
    calls: list[httpx.Request] = []
    kv = FakeKV()

    async def run() -> str | None:
        dec = _decoder(_ok_handler(calls), kv)
        try:
            return await dec.decode(_url(AID_0))
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == PUB_0
    assert [c.method for c in calls] == ["GET", "POST"]
    assert str(calls[0].url).startswith(GNEWS_PREFIX + AID_0)
    assert str(calls[1].url) == BATCH_URL
    assert calls[1].headers["content-type"] == "application/x-www-form-urlencoded;charset=UTF-8"
    assert all(c.headers["user-agent"] == UA for c in calls)
    assert kv.data[f"{KV_DECODED_PREFIX}{AID_0}"] == PUB_0


def test_cache_hit_makes_no_requests() -> None:
    calls: list[httpx.Request] = []
    kv = FakeKV()
    kv.data[f"{KV_DECODED_PREFIX}{AID_1}"] = PUB_1

    async def run() -> str | None:
        dec = _decoder(_ok_handler(calls), kv)
        try:
            return await dec.decode(_url(AID_1))
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == PUB_1
    assert calls == []


NO_LINK_BATCH = ')]}\'\n\n[["wrb.fr","Fbv4je","[\\"something_else\\",\\"https://a.example/x\\",1]"]]'
CONSENT_PAGE = (
    "<html><head><title>Before you continue to Google</title></head>"
    "<body><form action='https://consent.google.com/save'>We use cookies. Accept all</form></body></html>"
)


def test_verifiable_no_link_answer_is_cached_as_empty_and_not_refetched() -> None:
    calls: list[httpx.Request] = []
    kv = FakeKV()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, text=_read("article_0_cwiz.html"))
        return httpx.Response(200, text=NO_LINK_BATCH)

    async def run() -> tuple[str | None, str | None]:
        dec = _decoder(handler, kv)
        try:
            first = await dec.decode(_url(AID_0))
            second = await dec.decode(_url(AID_0))
            return first, second
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == (None, None)
    assert kv.data[f"{KV_DECODED_PREFIX}{AID_0}"] == ""
    assert len(calls) == 2  # GET + POST once; the second decode came from the cached no-link answer


@pytest.mark.parametrize("via_consent_redirect", [False, True])
def test_consent_page_is_not_cached_and_next_decode_retries(via_consent_redirect: bool) -> None:
    kv = FakeKV()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if via_consent_redirect and request.url.host == "news.google.com":
            return httpx.Response(302, headers={"location": "https://consent.google.com/ml?continue=x"})
        return httpx.Response(200, text=CONSENT_PAGE, headers={"content-type": "text/html; charset=utf-8"})

    async def run() -> tuple[str | None, str | None]:
        dec = _decoder(handler, kv)
        try:
            first = await dec.decode(_url(AID_0))
            second = await dec.decode(_url(AID_0))
            return first, second
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == (None, None)
    assert f"{KV_DECODED_PREFIX}{AID_0}" not in kv.data  # nothing cached, so the id is not stuck
    assert KV_PAUSED_UNTIL not in kv.data
    assert len(calls) == (4 if via_consent_redirect else 2)  # both decodes hit the network again


def test_consent_pages_in_one_batch_do_not_pause_the_decoder() -> None:
    kv = FakeKV()
    calls: list[httpx.Request] = []
    aids = [AID_0, AID_1, "CBMiAAA1", "CBMiBBB2"]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text=CONSENT_PAGE)

    async def run() -> dict[str, str]:
        dec = _decoder(handler, kv)
        try:
            return await dec.decode_many([_url(a) for a in aids])
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == {}
    assert len(calls) == len(aids)  # every id was tried; none counted as a failure streak
    assert KV_PAUSED_UNTIL not in kv.data
    assert not any(k.startswith(KV_DECODED_PREFIX) for k in kv.data)


def test_transient_500_is_not_cached() -> None:
    kv = FakeKV()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    async def run() -> str | None:
        dec = _decoder(handler, kv)
        try:
            return await dec.decode(_url(AID_0))
        finally:
            await dec.aclose()

    assert asyncio.run(run()) is None
    assert f"{KV_DECODED_PREFIX}{AID_0}" not in kv.data
    assert KV_PAUSED_UNTIL not in kv.data


def test_transport_error_returns_none_and_never_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    async def run() -> str | None:
        dec = _decoder(handler, FakeKV())
        try:
            return await dec.decode(_url(AID_0))
        finally:
            await dec.aclose()

    assert asyncio.run(run()) is None


def test_non_redirect_url_returns_none_without_requests() -> None:
    calls: list[httpx.Request] = []

    async def run() -> str | None:
        dec = _decoder(_ok_handler(calls), FakeKV())
        try:
            return await dec.decode("https://www.reuters.com/x")
        finally:
            await dec.aclose()

    assert asyncio.run(run()) is None
    assert calls == []


def test_429_pauses_decoder_for_six_hours() -> None:
    kv = FakeKV()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, text="slow down")

    async def run() -> tuple[str | None, str | None]:
        dec = _decoder(handler, kv)
        try:
            first = await dec.decode(_url(AID_0))
            second = await dec.decode(_url(AID_1))  # paused: no request
            return first, second
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == (None, None)
    assert len(calls) == 1
    until = datetime.fromisoformat(kv.data[KV_PAUSED_UNTIL])
    assert until - datetime.now(UTC) > timedelta(hours=5, minutes=50)
    assert f"{KV_DECODED_PREFIX}{AID_0}" not in kv.data  # refusals are never cached as permanent


def test_decode_waiting_on_lock_does_not_request_after_concurrent_429() -> None:
    kv = FakeKV()
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        await asyncio.sleep(0.01)  # yield while holding the lock so the second decode queues on it
        return httpx.Response(429, text="slow down")

    async def run() -> list[str | None]:
        dec = _decoder(handler, kv)
        try:
            # The first decode takes the lock and gets a 429; the second was already waiting on the lock,
            # so it must re-check the pause after acquiring it and send no request.
            return list(await asyncio.gather(dec.decode(_url(AID_0)), dec.decode(_url(AID_1))))
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == [None, None]
    assert len(calls) == 1
    assert KV_PAUSED_UNTIL in kv.data


def test_403_also_pauses_for_six_hours() -> None:
    kv = FakeKV()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="no")

    async def run() -> None:
        dec = _decoder(handler, kv)
        try:
            assert await dec.decode(_url(AID_0)) is None
        finally:
            await dec.aclose()

    asyncio.run(run())
    until = datetime.fromisoformat(kv.data[KV_PAUSED_UNTIL])
    assert until - datetime.now(UTC) > timedelta(hours=5, minutes=50)


def test_decode_many_pauses_after_three_consecutive_failures() -> None:
    kv = FakeKV()
    calls: list[httpx.Request] = []
    aids = [AID_0, AID_1, "CBMiAAA1", "CBMiBBB2", "CBMiCCC3"]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, text="boom")

    async def run() -> dict[str, str]:
        dec = _decoder(handler, kv)
        try:
            return await dec.decode_many([_url(a) for a in aids], limit=40)
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == {}
    assert len(calls) == 3  # stopped after the third consecutive failure
    until = datetime.fromisoformat(kv.data[KV_PAUSED_UNTIL])
    delta = until - datetime.now(UTC)
    assert timedelta(minutes=25) < delta <= timedelta(minutes=30)


def test_decode_many_returns_empty_while_paused() -> None:
    kv = FakeKV()
    kv.data[KV_PAUSED_UNTIL] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    calls: list[httpx.Request] = []

    async def run() -> dict[str, str]:
        dec = _decoder(_ok_handler(calls), kv)
        try:
            return await dec.decode_many([_url(AID_0)])
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == {}
    assert calls == []


def test_decode_many_success_filters_non_redirects_and_respects_limit() -> None:
    calls: list[httpx.Request] = []
    kv = FakeKV()
    urls = [
        "https://www.reuters.com/markets/x",
        _url(AID_0),
        _url(AID_0),  # duplicate
        _url(AID_1),
        "https://news.google.com/topstories",
    ]

    async def run() -> dict[str, str]:
        dec = _decoder(_ok_handler(calls), kv)
        try:
            return await dec.decode_many(urls, limit=40)
        finally:
            await dec.aclose()

    result = asyncio.run(run())
    assert result == {_url(AID_0): PUB_0, _url(AID_1): PUB_1}
    assert len(calls) == 4  # two decodes, two requests each


def test_decode_many_limit_caps_network_attempts() -> None:
    calls: list[httpx.Request] = []

    async def run() -> dict[str, str]:
        dec = _decoder(_ok_handler(calls), FakeKV())
        try:
            return await dec.decode_many([_url(AID_0), _url(AID_1)], limit=1)
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == {_url(AID_0): PUB_0}
    assert len(calls) == 2


def test_decode_many_cache_hits_do_not_consume_limit() -> None:
    kv = FakeKV()
    kv.data[f"{KV_DECODED_PREFIX}{AID_0}"] = PUB_0
    calls: list[httpx.Request] = []

    async def run() -> dict[str, str]:
        dec = _decoder(_ok_handler(calls), kv)
        try:
            return await dec.decode_many([_url(AID_0), _url(AID_1)], limit=1)
        finally:
            await dec.aclose()

    assert asyncio.run(run()) == {_url(AID_0): PUB_0, _url(AID_1): PUB_1}


def test_pacing_spaces_decodes() -> None:
    calls: list[httpx.Request] = []
    stamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stamps.append(asyncio.get_running_loop().time())
        return _ok_handler(calls)(request)

    async def run() -> None:
        dec = _decoder(handler, FakeKV(), min_interval_s=0.2)
        try:
            await dec.decode_many([_url(AID_0), _url(AID_1)])
        finally:
            await dec.aclose()

    asyncio.run(run())
    first_gap = stamps[2] - stamps[0]  # GET of decode #2 relative to GET of decode #1
    assert first_gap >= 0.18
