"""Live acceptance gate for awareness.markets v2 (spec §8).

Runs read-only GET checks against a running service and prints PASS/FAIL per check with the numbers behind
it. Exit code 1 when any check fails. Nothing is written to the service.

    python scripts/acceptance_live.py [--base http://127.0.0.1:8086] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
    numbers: dict[str, Any] = field(default_factory=dict)


class Gate:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/") + "/v1/markets"
        self.client = httpx.Client(timeout=60)
        self.checks: list[Check] = []
        self.now = datetime.now(UTC)

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        res = self.client.get(self.base + path, params={k: v for k, v in params.items() if v is not None})
        res.raise_for_status()
        return res.json()

    def add(self, name: str, passed: bool, detail: str, **numbers: Any) -> None:
        self.checks.append(Check(name, bool(passed), detail, numbers))

    # ── news ──────────────────────────────────────────────────────────────

    def news(self) -> None:
        body = self.get("/news", hours=24, limit=200)
        rows = body["data"]
        no_substance = [r for r in rows if not (r.get("display_summary") or r.get("substance") in ("full", "summary"))]
        # Same thresholds as the quality gate (official publishers are exempt there, so they are here too).
        from awareness.markets.config import get_markets_settings  # noqa: PLC0415
        from awareness.markets.news.quality import (  # noqa: PLC0415
            _OFFICIAL_KINDS,
            LEARNED_CAP,
            LEARNED_PROMO_CAP,
        )
        from awareness.markets.sources.registry import PublisherRegistry  # noqa: PLC0415

        registry = PublisherRegistry.load(get_markets_settings().config_file("publishers.yaml"))
        official = {p.id for p in registry.all() if p.kind in _OFFICIAL_KINDS}
        learned_bad = [
            r for r in rows
            if r.get("publisher_id") not in official
            and ((r.get("relevance") or {}).get("offtopic", 0) >= LEARNED_CAP
                 or (r.get("relevance") or {}).get("promo", 0) >= LEARNED_PROMO_CAP)
        ]
        gnews = [r for r in rows if str(r.get("url", "")).startswith("https://news.google.com/")]
        publishers = {r.get("publisher_id") for r in rows}
        self.add("news.substance", not no_substance and bool(rows),
                 "every default item has substance or a corroborating summary",
                 items=len(rows), without_substance=len(no_substance),
                 examples=[r["title"][:80] for r in no_substance[:3]])
        self.add("news.learned_caps", not learned_bad, "no learned offtopic/promo item in the default view",
                 offenders=len(learned_bad), examples=[r["title"][:80] for r in learned_bad[:3]])
        self.add("news.links", not gnews, "no unresolved news.google.com links", unresolved=len(gnews))
        self.add("news.breadth", len(publishers) >= 12 and len(rows) >= 40, ">= 12 publishers and >= 40 items in 24 h",
                 publishers=len(publishers), items=len(rows))
        stories = self.get("/stories", hours=24, limit=50)["data"]
        multi = [s for s in stories if (s.get("corroboration") or 1) >= 2]
        share = len(multi) / len(stories) if stories else 0.0
        self.add("news.corroboration", share >= 0.20, ">= 20% of the top 50 stories have >= 2 publishers",
                 stories=len(stories), multi_source=len(multi), share=round(share, 3))

    # ── economic calendar ─────────────────────────────────────────────────

    def econ(self) -> None:
        today = self.now.date()
        ahead = self.get("/calendar/economic", **{"from": today.isoformat(), "to": (today + timedelta(days=7)).isoformat()},
                         min_importance=3)["data"]
        mql5_countries = {"US", "EU", "DE", "FR", "IT", "ES", "GB", "JP", "CN", "CA", "AU", "NZ", "CH"}
        upcoming = [e for e in ahead if e["country"] in mql5_countries and not e.get("is_past")]
        # Ruling (2026-11-29): consensus is measured inside the consensus providers' published horizon. MQL5 and
        # ForexFactory publish one week at a time and no honest source carries next week's forecasts before they roll
        # over; schedule-only rows (FRED calendar, BEA, frozen Nasdaq copies) and value-less rows (speeches) are
        # reported but not counted. A Kalshi market-implied value counts as an expectation.
        consensus_rows = [e for e in upcoming if {s["provider"] for s in e["sources"]} & {"mql5", "forexfactory"}
                          and (e.get("previous") is not None or e.get("forecast") is not None)]
        with_forecast = [e for e in consensus_rows if e.get("forecast") is not None or e.get("market_implied")]
        share = len(with_forecast) / len(consensus_rows) if consensus_rows else 0.0
        schedule_only = [e for e in upcoming if e not in consensus_rows]
        self.add("econ.consensus", share >= 0.8 and bool(consensus_rows),
                 ">= 80% of importance-3 numeric releases a consensus provider lists for the next 7 days have a "
                 "forecast or market-implied value", events=len(consensus_rows), with_forecast=len(with_forecast),
                 share=round(share, 3), schedule_only=len(schedule_only),
                 missing=[f"{e['country']} {e['title']}" for e in consensus_rows if e not in with_forecast][:6])
        past = self.get("/calendar/economic", **{"from": (today - timedelta(days=7)).isoformat(),
                                                 "to": today.isoformat()}, min_importance=2)["data"]
        cutoff = self.now - timedelta(hours=48)
        stuck = [e for e in past if e.get("status") == "scheduled" and (e.get("forecast") or e.get("previous"))
                 and datetime.fromisoformat(e["scheduled_at"]) < cutoff]
        released = [e for e in past if e.get("status") == "released"]
        self.add("econ.reconciled", not stuck, "no numeric release left 'scheduled' 48 h after its time",
                 stuck=len(stuck), released=len(released), examples=[f"{e['country']} {e['title']}" for e in stuck[:3]])
        observances = [e for e in ahead + past if e.get("category") == "holiday"]
        self.add("econ.no_observances", not observances, "holidays/observances excluded from the economic calendar",
                 found=len(observances))

    # ── corporate calendar ────────────────────────────────────────────────

    def corp(self) -> None:
        today = self.now.date()
        rows = self.get("/calendar/corporate", **{"from": today.isoformat(), "to": (today + timedelta(days=30)).isoformat()},
                        types="earnings", limit=5000)["data"]
        us = [r for r in rows if r.get("symbol") and not str(r["symbol"]).endswith(".IS")]
        # Ruling (2026-11-29): analysts cover large companies; micro caps and foreign OTC listings (5-letter F/Y
        # tickers) often have no published estimate anywhere. Coverage is measured on US listings with a market cap of
        # at least $2B; total count stays a separate floor. Weekday balance guards against a date shift.
        large = [r for r in us if ((r.get("fields") or {}).get("market_cap_musd") or 0) >= 2000
                 and not (len(str(r["symbol"])) == 5 and str(r["symbol"])[-1] in "FY")]
        with_est = [r for r in large if (r.get("fields") or {}).get("eps_estimate") is not None]
        share = len(with_est) / len(large) if large else 0.0
        weekdays = {d: 0 for d in ("Mon", "Tue", "Wed", "Thu", "Fri")}
        for r in us:
            day = date.fromisoformat(r["date"]).strftime("%a")
            if day in weekdays:
                weekdays[day] += 1
        balanced = min(weekdays.values()) > 0
        self.add("corp.coverage", len(us) >= 300 and share >= 0.8 and balanced,
                 ">= 300 US earnings in 30 days, >= 80% of $2B+ US listings with an EPS estimate, every weekday present",
                 events=len(us), large=len(large), with_estimate=len(with_est), share=round(share, 3), weekdays=weekdays,
                 missing=[r["symbol"] for r in large if r not in with_est][:8])
        past = self.get("/calendar/corporate", **{"from": (today - timedelta(days=14)).isoformat(),
                                                  "to": (today - timedelta(days=3)).isoformat()}, types="earnings",
                        limit=5000)["data"]
        stuck = [r for r in past if r.get("status") in ("scheduled", "confirmed", "estimated")]
        self.add("corp.reconciled", not stuck, "no past earnings left pending", stuck=len(stuck),
                 examples=[f"{r['symbol']} {r['date']}" for r in stuck[:3]])

    # ── sentiment ─────────────────────────────────────────────────────────

    def sentiment(self) -> None:
        regime = self.get("/sentiment/regime")["data"]["market"]
        self.add("sentiment.regime", regime["components_used"] >= 6, ">= 6 fresh components in the risk-appetite index",
                 used=regime["components_used"], score=regime["score"], label=regime["label"])
        watch = self.get("/watchlist")["data"]
        thin = {}
        for sym in watch:
            card = self.get(f"/sentiment/symbol/{sym}")["data"]
            if card["available_sections"] < 3:
                thin[sym] = card["available_sections"]
        self.add("sentiment.cards", not thin, "every watchlist symbol card has >= 3 available sections",
                 symbols=len(watch), thin=thin)
        a = self.get("/sentiment/entity/THYAO")["data"]["count"]
        b = self.get("/sentiment/entity/THYAO.IS")["data"]["count"]
        self.add("sentiment.bist_alias", a == b, "THYAO and THYAO.IS return the same news-tone count", thyao=a, thyao_is=b)

    # ── operations ────────────────────────────────────────────────────────

    def ops(self) -> None:
        status = self.get("/status")["data"]
        down = {r["dataset"]: r["status"] for r in status if r["status"] in ("down", "empty")}
        self.add("ops.datasets", not down, "no dataset down or empty", down=down)

    def run(self) -> int:
        for section in (self.news, self.econ, self.corp, self.sentiment, self.ops):
            try:
                section()
            except Exception as exc:  # a broken endpoint is a failed check, not a crash
                self.add(f"{section.__name__}.error", False, f"{type(exc).__name__}: {exc}")
        return 0 if all(c.passed for c in self.checks) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8086")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    gate = Gate(args.base)
    code = gate.run()
    if args.json:
        print(json.dumps([c.__dict__ for c in gate.checks], indent=1, default=str))
    else:
        for c in gate.checks:
            print(f"{'PASS' if c.passed else 'FAIL'}  {c.name:24s} {c.detail}  {json.dumps(c.numbers, default=str)}")
        print(f"\n{sum(c.passed for c in gate.checks)}/{len(gate.checks)} checks passed at {date.today().isoformat()}")
    sys.exit(code)


if __name__ == "__main__":
    main()
