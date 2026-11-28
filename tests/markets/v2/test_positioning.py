"""v2 T14: CFTC Commitments of Traders and FINRA daily short sale volume (spec §7.2).

Fixtures are real payloads captured on 2026-11-29 (see tests/markets/fixtures/v2/{cftc,finra}). No test touches
the network: the collectors run against a fake fetcher that serves those fixtures.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import Fetcher, FetchError, FetchResult, HostCoolingDown, guard_key
from awareness.markets.sentiment import positioning as pos
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
TFF_ES = FIXTURES / "cftc" / "tff_es_20rows.json"
DISAGG_GOLD = FIXTURES / "cftc" / "disagg_gold_15rows.json"
FINRA_FILE = FIXTURES / "finra" / "CNMSshvol20261127.txt"
FINRA_HOLIDAY_403 = FIXTURES / "finra" / "CNMSshvol20261126_absent_403.xml"


# ── helpers ───────────────────────────────────────────────────────────────


class FakeFetcher:
    """Serves ``route(url)``: bytes (200), an Exception to raise, or ``None`` for an unexpected request."""

    def __init__(self, route: Callable[[str], bytes | Exception]) -> None:
        self.route = route
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, url: str, **kw: Any) -> FetchResult:
        self.calls.append((url, kw))
        outcome = self.route(url)
        if isinstance(outcome, Exception):
            raise outcome
        return FetchResult(url=url, status=200, content=outcome, headers={}, fetched_at=NOW)


def _ctx(tmp_path: Path, http: Any) -> CollectorContext:
    return CollectorContext(
        settings=MarketsSettings(
            data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon"
        ),
        store=MarketsStore(tmp_path / "m.sqlite"),
        http=http,
        registry=None,
        now=lambda: NOW,
    )


def _markets_by_code() -> dict[str, pos.CotMarket]:
    return {m.contract_market_code: m for m in pos.load_cot_markets().values()}


def _cot_route(url: str) -> bytes | Exception:
    if "gpe5-46if" in url:
        return TFF_ES.read_bytes()
    if "72hh-3qpy" in url:
        return DISAGG_GOLD.read_bytes()
    return FetchError(url, 404, "unexpected dataset")


# ── CFTC: markets, URL, net math ──────────────────────────────────────────


def test_cot_markets_yaml_matches_verified_codes() -> None:
    markets = pos.load_cot_markets()
    codes = {key: m.contract_market_code for key, m in markets.items()}
    assert codes == {
        "ES": "13874A",
        "NQ": "209742",
        "RTY": "239742",
        "ZN": "043602",
        "ZB": "020601",
        "ZT": "042601",
        "6E": "099741",
        "6J": "097741",
        "6B": "096742",
        "6C": "090741",
        "6A": "232741",
        "BTC": "133741",
        "ETH": "146021",
        "CL": "067651",
        "NG": "023651",
        "GC": "088691",
        "SI": "084691",
        "HG": "085692",
    }
    assert {m.report for m in markets.values()} == {"tff", "disagg"}
    assert markets["ES"].group == "lev_money"
    assert markets["GC"].group == "m_money"


def test_load_cot_markets_rejects_bad_group(tmp_path: Path) -> None:
    bad = tmp_path / "cot.yaml"
    bad.write_text(
        'markets:\n  XX:\n    name: X\n    report: tff\n    contract_market_code: "1"\n    group: m_money\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not in report"):
        pos.load_cot_markets(bad)


def test_cot_url_is_futures_only_newest_first_with_limit() -> None:
    url = pos.cot_url("tff", ["13874A", "043602"], date(2023, 11, 29), 320)
    params = httpx.URL(url).params
    assert url.startswith("https://publicreporting.cftc.gov/resource/gpe5-46if.json")
    assert params["$where"] == (
        "cftc_contract_market_code in('13874A','043602') AND futonly_or_combined='FutOnly' "
        "AND report_date_as_yyyy_mm_dd >= '2023-11-29T00:00:00.000'"
    )
    assert params["$order"] == "report_date_as_yyyy_mm_dd DESC"
    assert params["$limit"] == "320"
    assert "lev_money_positions_long" in params["$select"]


def test_tff_net_math_on_real_fixture() -> None:
    rows = json.loads(TFF_ES.read_text(encoding="utf-8"))
    url = pos.cot_url("tff", ["13874A"], date(2023, 11, 29), 20)
    points = pos.parse_cot_rows(
        rows, markets_by_code=_markets_by_code(), report="tff", fetched_at=NOW, url=url
    )
    assert len(points) == 2 * len(rows)  # every fixture row is complete: net plus net_pct_oi
    latest = [p for p in points if p.ts == datetime(2026, 11, 17, 20, 30, tzinfo=UTC)]
    net = next(p for p in latest if p.indicator == "cot.ES.net")
    pct = next(p for p in latest if p.indicator == "cot.ES.net_pct_oi")
    # lev_money long 197833 - short 432811; open interest 2096958
    assert net.value == pytest.approx(197833 - 432811)
    assert pct.value == pytest.approx((197833 - 432811) / 2096958 * 100.0)
    assert net.label == "E-mini S&P 500"
    assert net.meta["group"] == "lev_money"
    assert net.meta["report"] == "tff"
    assert net.meta["open_interest"] == 2096958.0
    # asset manager 1122337 - 227288; dealer 189843 - 977219
    assert net.meta["other_groups"] == {"asset_mgr": 895049.0, "dealer": -787376.0}
    assert net.source.provider == "cftc"
    assert net.source.url == url
    assert net.source.fetched_at == NOW


def test_disagg_managed_money_net_on_real_fixture() -> None:
    rows = json.loads(DISAGG_GOLD.read_text(encoding="utf-8"))
    points = pos.parse_cot_rows(
        rows, markets_by_code=_markets_by_code(), report="disagg", fetched_at=NOW, url="u"
    )
    latest = [p for p in points if p.ts == datetime(2026, 11, 17, 20, 30, tzinfo=UTC)]
    net = next(p for p in latest if p.indicator == "cot.GC.net")
    # m_money long 121994 - short 19052
    assert net.value == pytest.approx(121994 - 19052)
    assert net.meta["group"] == "m_money"
    # producer/merchant 20252 - 24843
    assert net.meta["other_groups"] == {"prod_merc": -4591.0}
    pct = next(p for p in latest if p.indicator == "cot.GC.net_pct_oi")
    assert pct.value == pytest.approx((121994 - 19052) / 407834 * 100.0)


def test_cot_missing_and_malformed_values_are_skipped() -> None:
    base = json.loads(TFF_ES.read_text(encoding="utf-8"))[0]
    blank_long = {**base, "lev_money_positions_long": ""}
    text_short = {**base, "lev_money_positions_short": "n/a"}
    unknown_code = {**base, "cftc_contract_market_code": "999999"}
    bad_date = {**base, "report_date_as_yyyy_mm_dd": "not-a-date"}
    zero_oi = {**base, "open_interest_all": "0"}
    not_a_row = "garbage"
    points = pos.parse_cot_rows(
        [blank_long, text_short, unknown_code, bad_date, not_a_row, zero_oi],
        markets_by_code=_markets_by_code(),
        report="tff",
        fetched_at=NOW,
        url="u",
    )
    # only the zero-open-interest row survives, with a net but no pct (pct would divide by zero)
    assert [p.indicator for p in points] == ["cot.ES.net"]
    assert points[0].meta["open_interest"] == 0.0


def test_cot_collector_first_run_backfills_then_runs_incremental(tmp_path: Path) -> None:
    http = FakeFetcher(_cot_route)
    ctx = _ctx(tmp_path, http)
    result = asyncio.run(pos.CftcCotCollector().run(ctx))
    assert result.items > 0
    assert ctx.store.kv_get("cot.backfill:tff") is not None
    assert ctx.store.kv_get("cot.backfill:disagg") is not None
    first_urls = [httpx.URL(u).params["$where"] for u, _ in http.calls]
    # first run: three years back
    assert all("2023-11-30T00:00:00.000" in w or "2023-11-29T00:00:00.000" in w for w in first_urls)
    assert ctx.store.latest_indicator("cot.ES.net").ts == datetime(2026, 11, 17, 20, 30, tzinfo=UTC)
    assert ctx.store.latest_indicator("cot.GC.net_pct_oi") is not None

    http.calls.clear()
    asyncio.run(pos.CftcCotCollector().run(ctx))
    incremental = [httpx.URL(u).params["$where"] for u, _ in http.calls]
    # later runs: last 8 weeks (2026-11-29 minus 56 days)
    assert all("2026-10-04T00:00:00.000" in w for w in incremental)


def test_cot_one_report_failing_is_a_note_not_a_failure(tmp_path: Path) -> None:
    def route(url: str) -> bytes | Exception:
        if "72hh-3qpy" in url:
            return FetchError(url, 503, "service unavailable")
        return _cot_route(url)

    ctx = _ctx(tmp_path, FakeFetcher(route))
    result = asyncio.run(pos.CftcCotCollector().run(ctx))
    assert result.items > 0
    assert any("503" in note for note in result.notes)
    assert ctx.store.kv_get("cot.backfill:tff") is not None
    assert ctx.store.kv_get("cot.backfill:disagg") is None  # retried as a backfill next run


def test_cot_all_reports_failing_raises(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 500, "boom")))
    with pytest.raises(FetchError):
        asyncio.run(pos.CftcCotCollector().run(ctx))


# ── FINRA: parsing, universe, points ──────────────────────────────────────


def test_normalize_symbol_share_classes() -> None:
    assert pos.normalize_symbol("BRK/B") == "BRK-B"
    assert pos.normalize_symbol(" brk.b ") == "BRK-B"
    assert pos.normalize_symbol("AMPX/WS") == "AMPX-WS"
    assert pos.normalize_symbol("   ") is None


def test_finra_parse_real_fixture() -> None:
    text = FINRA_FILE.read_text(encoding="utf-8")
    rows, rejected = pos.parse_finra_daily(text, day=date(2026, 11, 27))
    by_symbol = {r.symbol: r for r in rows}
    assert rejected == 0
    assert len(rows) == 383  # header and trailer excluded
    aapl = by_symbol["AAPL"]
    assert aapl.short_volume == pytest.approx(4840222.601597)
    assert aapl.total_volume == pytest.approx(9928082.054845)
    assert aapl.short_exempt_volume == 19564.0
    assert "BRK-B" in by_symbol  # the file writes BRK/B
    assert "BRK/B" not in by_symbol


def test_finra_parse_rejects_bad_rows_and_ignores_trailer() -> None:
    text = "\n".join(
        [
            "Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market",
            "20261127|GOOD|100|5|400|B,Q,N",
            "20261127|BLANK||5|400|B,Q,N",
            "20261127|ZEROTOT|1|0|0|Q",
            "20261127|OVER|500|0|400|Q",
            "20261127|NEG|-1|0|400|Q",
            "20261126|WRONGDAY|100|0|400|Q",
            "20261127|NOSHORT|abc|0|400|Q",
            "",
            "7",
        ]
    )
    rows, rejected = pos.parse_finra_daily(text, day=date(2026, 11, 27))
    assert [r.symbol for r in rows] == ["GOOD"]
    assert rejected == 6
    assert rows[0].short_exempt_volume == 5.0


def test_finra_unexpected_header_yields_nothing() -> None:
    assert pos.parse_finra_daily("Foo|Bar\n1|2", day=date(2026, 11, 27)) == ([], 0)
    assert pos.parse_finra_daily("", day=date(2026, 11, 27)) == ([], 0)


def test_finra_universe_selection() -> None:
    rows = [
        pos.FinraRow("BIG", 10.0, 0.0, 1000.0),
        pos.FinraRow("MID", 10.0, 0.0, 500.0),
        pos.FinraRow("SMALL", 1.0, 0.0, 10.0),
        pos.FinraRow("WATCH", 1.0, 0.0, 5.0),
        pos.FinraRow("CORP", 1.0, 0.0, 5.0),
    ]
    universe = pos.select_finra_universe(
        rows, watchlist=["watch", "BRK.B"], corp_symbols=["CORP", "BRK-B"], top_n=2
    )
    assert universe == {"WATCH", "BRK-B", "CORP", "BIG", "MID"}


def test_finra_points_are_ratios_with_provenance() -> None:
    rows, _ = pos.parse_finra_daily(FINRA_FILE.read_text(encoding="utf-8"), day=date(2026, 11, 27))
    points = pos.finra_points(
        rows, {"AAPL", "BRK-B", "NOTHERE"}, day=date(2026, 11, 27), fetched_at=NOW, url="u"
    )
    assert {p.indicator for p in points} == {"finra.shvol:AAPL", "finra.shvol:BRK-B"}
    aapl = next(p for p in points if p.indicator == "finra.shvol:AAPL")
    assert aapl.value == pytest.approx(4840222.601597 / 9928082.054845)
    assert 0.0 <= aapl.value <= 1.0
    assert aapl.ts == datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    assert aapl.meta["total_volume"] == pytest.approx(9928082.054845)
    assert aapl.source.provider == "finra"


# ── FINRA: calendar, day selection, collector ─────────────────────────────


def test_trading_days_skip_thanksgiving_and_weekend() -> None:
    days = pos.trading_days_back(date(2026, 11, 29), lookback_days=6)
    assert days == [date(2026, 11, 27), date(2026, 11, 25), date(2026, 11, 24), date(2026, 11, 23)]


def test_select_finra_days_recent_then_bounded_backfill() -> None:
    sessions = pos.trading_days_back(date(2026, 11, 29), lookback_days=260)
    recent = sessions[:5]
    # nothing stored: the 5 recent sessions plus 15 older ones
    selected = pos.select_finra_days(sessions, {}, stored_total=0)
    assert len(selected) == 20
    assert selected == sorted(selected)
    assert set(recent) <= set(selected)
    # target reached: only the recent sessions that are not stored yet
    assert pos.select_finra_days(sessions, {}, stored_total=120) == sorted(recent)
    # stored and absent markers are not fetched again (absent older days stay skipped)
    markers = {sessions[5]: {"status": "absent"}, sessions[0]: {"status": "stored"}}
    chosen = pos.select_finra_days(sessions, markers, stored_total=1)
    assert sessions[0] not in chosen
    assert sessions[5] not in chosen


def _finra_route(url: str) -> bytes | Exception:
    if url.endswith("CNMSshvol20261127.txt"):
        return FINRA_FILE.read_bytes()
    return FetchError(url, 403, "Access Denied")


def test_finra_collector_stores_universe_and_marks_days(tmp_path: Path) -> None:
    http = FakeFetcher(_finra_route)
    ctx = _ctx(tmp_path, http)
    ctx.store.set_watchlist(["AAPL", "NVDA"])
    result = asyncio.run(pos.FinraShortVolumeCollector().run(ctx))

    requested = [u.rsplit("CNMSshvol", 1)[1] for u, _ in http.calls]
    assert "20261126.txt" not in " ".join(requested)  # Thanksgiving is not a session: never requested
    assert all(kw.get("guard_scope") == "finra-daily" for _, kw in http.calls)

    aapl = ctx.store.latest_indicator("finra.shvol:AAPL")
    assert aapl is not None
    assert aapl.ts == datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    # universe = top 300 by TotalVolume; the watchlist (AAPL, NVDA) is inside that top 300 on this day
    assert result.items == 300
    assert ctx.store.latest_indicator("finra.shvol:NVDA") is not None
    assert ctx.store.kv_get("finra.day:2026-11-27")["status"] == "stored"
    assert ctx.store.kv_get("finra.day:2026-11-25")["status"] == "absent"
    assert ctx.store.kv_get("finra.day:2026-11-25")["http_status"] == 403


def test_finra_collector_does_not_refetch_stored_days(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(_finra_route))
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    http = FakeFetcher(_finra_route)
    ctx.http = http
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert not any(url.endswith("CNMSshvol20261127.txt") for url, _ in http.calls)


def test_finra_absent_days_are_not_a_failure(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 403, "Access Denied")))
    result = asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert result.items == 0
    assert any("absent" in note for note in result.notes)


def test_finra_unpublished_today_is_not_requested_before_publish_time(tmp_path: Path) -> None:
    # NOW is 12:00 UTC on 2026-11-29: today's file is not expected yet, so it is never probed (a 403 here
    # would be publication lag counted as a refusal). Repeated runs must not change that.
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 403, "Access Denied")))
    for _ in range(3):
        asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    probed = [u for u, _ in ctx.http.calls]
    assert not any(u.endswith("CNMSshvol20261129.txt") for u in probed)
    assert ctx.store.kv_get("finra.day:2026-11-29") is None


def test_finra_old_absent_days_are_final_across_runs(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 403, "Access Denied")))
    # first run: 11-27 is 2 days old (pending, still re-checked); 11-25 and older are 4+ days old (final absent)
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert ctx.store.kv_get("finra.day:2026-11-27")["status"] == "pending"
    assert ctx.store.kv_get("finra.day:2026-11-25")["status"] == "absent"
    second = FakeFetcher(lambda url: FetchError(url, 403, "Access Denied"))
    ctx.http = second
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    probed_days = {u.rsplit("CNMSshvol", 1)[1][:8] for u, _ in second.calls}
    assert "20261127" in probed_days  # pending: re-checked
    assert "20261125" not in probed_days  # final absent: never re-probed
    assert "20261124" not in probed_days


def test_finra_trading_day_403_then_200_on_later_run_stores_it(tmp_path: Path) -> None:
    # the file for 2026-11-27 is not published at the first check (after the 23:00 gate) and appears later
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 403, "Access Denied")))
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert ctx.store.kv_get("finra.day:2026-11-27")["status"] == "pending"
    assert ctx.store.latest_indicator("finra.shvol:AAPL") is None

    ctx.http = FakeFetcher(_finra_route)
    ctx.now = lambda: NOW + timedelta(hours=6)
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert ctx.store.kv_get("finra.day:2026-11-27")["status"] == "stored"
    assert ctx.store.latest_indicator("finra.shvol:AAPL") is not None


def test_finra_pending_day_becomes_final_absent_after_grace(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 403, "Access Denied")))
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert ctx.store.kv_get("finra.day:2026-11-27")["status"] == "pending"
    # 2026-12-02: 11-27 is 5 days old, past the grace period, and is re-probed once more
    ctx.now = lambda: datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    ctx.http = FakeFetcher(lambda url: FetchError(url, 403, "Access Denied"))
    asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert ctx.store.kv_get("finra.day:2026-11-27")["status"] == "absent"


def test_finra_absent_403_streak_trips_hostguard_boundary(tmp_path: Path) -> None:
    # Pins the current HostGuard boundary: absent-day 403s are refusals in the finra-daily scope. Three in a row
    # (with no 2xx in between) cool the scope down, and the collector stops with HostCoolingDown. Exempting
    # absent statuses needs a change to http.py, which is outside the T14 brief (owner decision).
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(403, text="Access Denied")

    async def no_sleep(_seconds: float) -> None:
        return None

    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    store = MarketsStore(tmp_path / "m.sqlite")
    fetcher = Fetcher(settings, kv=store, transport=httpx.MockTransport(handler), sleep=no_sleep)
    ctx = CollectorContext(settings=settings, store=store, http=fetcher, registry=None, now=lambda: NOW)
    with pytest.raises(HostCoolingDown):
        asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert len(seen) == 3
    assert store.kv_get(guard_key("cdn.finra.org", "finra-daily")) is not None


def test_finra_host_cooling_down_stops_the_run(tmp_path: Path) -> None:
    http = FakeFetcher(
        lambda url: HostCoolingDown(url, "cdn.finra.org", NOW + timedelta(hours=6), "3 refusals")
    )
    ctx = _ctx(tmp_path, http)
    with pytest.raises(HostCoolingDown):
        asyncio.run(pos.FinraShortVolumeCollector().run(ctx))
    assert len(http.calls) == 1


def test_finra_server_error_is_a_failure(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(lambda url: FetchError(url, 500, "boom")))
    with pytest.raises(FetchError):
        asyncio.run(pos.FinraShortVolumeCollector().run(ctx))


def test_real_holiday_403_body_is_a_refusal_page_not_data() -> None:
    body = FINRA_HOLIDAY_403.read_text(encoding="utf-8")
    rows, _ = pos.parse_finra_daily(body, day=date(2026, 11, 26))
    assert rows == []


def test_collector_registration_names() -> None:
    cot = pos.CftcCotCollector()
    fin = pos.FinraShortVolumeCollector()
    assert (cot.name, cot.interval_s) == ("sent.cftc_cot", 43200)
    assert (fin.name, fin.interval_s) == ("sent.finra_shvol", 21600)
