"""NLP backend status in /health, /status and /healthz: which backends actually run, and why not."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from awareness.markets.app import MarketsService, create_app
from awareness.markets.config import MarketsSettings
from awareness.markets.news.relevance import LearnedModels
from awareness.markets.nlp import sentiment
from awareness.markets.nlp.sentiment import SentimentScorer

TOP_KEYS = {"pipeline", "pipeline_error", "sentiment", "learned", "degraded", "reasons"}
SENTIMENT_KEYS = {"requested", "active", "fallback", "fallback_reason"}
LEARNED_KEYS = {"state", "model", "embed_model", "error"}


def _settings(tmp_path: Path, **overrides: Any) -> MarketsSettings:
    values: dict[str, Any] = {"data_dir": tmp_path / "markets", "autostart_runner": False, "sentiment_backend": "lexicon"}
    values.update(overrides)
    return MarketsSettings(**values)


def _service(tmp_path: Path, **overrides: Any) -> MarketsService:
    return MarketsService(_settings(tmp_path, **overrides), collectors=[])


def _close(svc: MarketsService) -> None:
    asyncio.run(svc.close())


def _assert_contract_keys(block: dict[str, Any]) -> None:
    assert set(block) == TOP_KEYS
    assert set(block["sentiment"]) == SENTIMENT_KEYS
    assert set(block["learned"]) == LEARNED_KEYS


# ── LearnedModels.status ─────────────────────────────────────────────────

def test_learned_status_does_not_load(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_load(self: LearnedModels) -> None:
        raise AssertionError("status must never call load()")

    monkeypatch.setattr(LearnedModels, "load", fail_load)
    models = LearnedModels("intfloat/multilingual-e5-small")
    status = models.status
    assert status == {
        "state": "not_loaded",
        "model": "aw-learned:multilingual-e5-small:v1",
        "embed_model": "intfloat/multilingual-e5-small",
        "error": None,
    }


def test_learned_status_unavailable_with_error() -> None:
    models = LearnedModels("x")
    models._loaded = True
    models.error = "E"
    assert models.status["state"] == "unavailable" and models.status["error"] == "E"


def test_learned_status_ready_when_embedder_and_head_present() -> None:
    models = LearnedModels("x")
    models._loaded = True
    models.embedder = object()
    models.relevance_head = object()
    assert models.status["state"] == "ready" and models.status["error"] is None


# ── SentimentScorer.fallback_reason ──────────────────────────────────────

def test_auto_backend_records_why_finbert_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_weights(model_name: str) -> tuple[Any, Any]:
        raise OSError("no weights")

    monkeypatch.setattr(sentiment, "_get_finbert_model", no_weights)
    scorer = SentimentScorer("auto")
    assert scorer.model == "lexicon:aw-fin-1"
    assert scorer.fallback_reason == "OSError: no weights"


def test_lexicon_backend_has_no_fallback_reason() -> None:
    assert SentimentScorer("lexicon").fallback_reason is None


def test_repeated_inference_failures_record_fallback_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_model = SimpleNamespace(config=SimpleNamespace(id2label={0: "positive"}))
    monkeypatch.setattr(sentiment, "_get_finbert_model", lambda name: (None, fake_model))

    def boom(self: Any, texts: Any, model_name: str) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(sentiment._FinBertRuntime, "score", boom)
    scorer = SentimentScorer("auto")
    assert scorer.model.startswith("finbert:")
    for _ in range(sentiment.MAX_INFERENCE_FAILURES):
        scorer.score_many(["Stocks rally on earnings"])
    assert scorer.model == "lexicon:aw-fin-1"
    assert scorer.fallback_reason == (
        f"FinBERT inference failed {sentiment.MAX_INFERENCE_FAILURES} times in a row: RuntimeError: boom"
    )


# ── MarketsService.nlp_status ────────────────────────────────────────────

def test_status_off_when_runner_never_started(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    try:
        block = svc.nlp_status()
    finally:
        _close(svc)
    _assert_contract_keys(block)
    assert block["pipeline"] == "off" and block["pipeline_error"] is None
    assert block["sentiment"] == {"requested": "lexicon", "active": None, "fallback": False, "fallback_reason": None}
    assert block["learned"]["state"] == "not_loaded"
    assert block["degraded"] is False and block["reasons"] == []


def test_status_building_after_start_runner_began(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    try:
        svc._pipeline_started = True
        block = svc.nlp_status()
    finally:
        _close(svc)
    assert block["pipeline"] == "building" and block["degraded"] is False


def test_pipeline_error_is_degraded(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    try:
        svc._pipeline_started = True
        svc.pipeline_error = "RuntimeError: no model"
        block = svc.nlp_status()
    finally:
        _close(svc)
    assert block["pipeline"] == "unavailable" and block["degraded"] is True
    assert block["reasons"] == [
        {"code": "pipeline_unavailable", "message": "news pipeline unavailable: RuntimeError: no model"}
    ]


def test_sentiment_fallback_is_degraded_with_reason(tmp_path: Path) -> None:
    svc = _service(tmp_path, sentiment_backend="auto")
    scorer = SimpleNamespace(model="lexicon:aw-fin-1", _requested="auto", fallback_reason="OSError: x")
    try:
        svc.pipeline = SimpleNamespace(scorer=scorer, learned=None)
        block = svc.nlp_status()
    finally:
        _close(svc)
    _assert_contract_keys(block)
    assert block["sentiment"] == {
        "requested": "auto",
        "active": "lexicon:aw-fin-1",
        "fallback": True,
        "fallback_reason": "OSError: x",
    }
    assert block["degraded"] is True
    assert block["reasons"] == [{
        "code": "sentiment_fallback",
        "message": "sentiment from lexicon fallback: FinBERT not loaded (OSError: x)",
    }]


def test_lexicon_requested_is_not_a_fallback(tmp_path: Path) -> None:
    svc = _service(tmp_path, sentiment_backend="lexicon")
    scorer = SimpleNamespace(model="lexicon:aw-fin-1", _requested="lexicon", fallback_reason=None)
    try:
        svc.pipeline = SimpleNamespace(scorer=scorer, learned=None)
        block = svc.nlp_status()
    finally:
        _close(svc)
    assert block["sentiment"]["fallback"] is False and block["sentiment"]["active"] == "lexicon:aw-fin-1"
    assert block["degraded"] is False


def test_finbert_active_is_not_degraded(tmp_path: Path) -> None:
    svc = _service(tmp_path, sentiment_backend="auto")
    scorer = SimpleNamespace(model="finbert:ProsusAI/finbert", _requested="auto", fallback_reason=None)
    try:
        svc.pipeline = SimpleNamespace(scorer=scorer, learned=None)
        block = svc.nlp_status()
    finally:
        _close(svc)
    assert block["sentiment"]["active"] == "finbert:ProsusAI/finbert"
    assert block["sentiment"]["fallback"] is False and block["degraded"] is False


def test_no_learned_models_is_disabled(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    try:
        svc.pipeline = SimpleNamespace(scorer=None, learned=None)
        block = svc.nlp_status()
    finally:
        _close(svc)
    _assert_contract_keys(block)
    assert block["learned"]["state"] == "disabled"
    assert block["learned"]["model"] is None
    assert block["degraded"] is False


def test_unavailable_learned_models_are_degraded(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    learned = LearnedModels("intfloat/multilingual-e5-small")
    learned._loaded = True
    learned.error = "FileNotFoundError: missing head"
    try:
        svc.pipeline = SimpleNamespace(scorer=None, learned=learned)
        block = svc.nlp_status()
    finally:
        _close(svc)
    assert block["learned"]["state"] == "unavailable"
    assert block["learned"]["model"] == "aw-learned:multilingual-e5-small:v1"
    assert block["reasons"] == [{
        "code": "learned_unavailable",
        "message": "learned relevance models unavailable: FileNotFoundError: missing head",
    }]


def test_reasons_come_in_contract_order(tmp_path: Path) -> None:
    svc = _service(tmp_path, sentiment_backend="auto")
    learned = LearnedModels("x")
    learned._loaded = True
    learned.error = "E"
    scorer = SimpleNamespace(model="lexicon:aw-fin-1", _requested="auto", fallback_reason="OSError: x")
    try:
        svc.pipeline = SimpleNamespace(scorer=scorer, learned=learned)
        svc.pipeline_error = None
        block = svc.nlp_status()
    finally:
        _close(svc)
    assert [r["code"] for r in block["reasons"]] == ["sentiment_fallback", "learned_unavailable"]


# ── HTTP surfaces ────────────────────────────────────────────────────────

def test_health_status_and_healthz_report_nlp(tmp_path: Path) -> None:
    # start_runner=False: the pipeline (and any model download) is never built.
    app = create_app(_settings(tmp_path), start_runner=False, collectors=[])
    with TestClient(app) as client:
        health = client.get("/v1/markets/health").json()["data"]["nlp"]
        status = client.get("/v1/markets/status").json()["meta"]["nlp"]
        healthz = client.get("/healthz").json()
    _assert_contract_keys(health)
    _assert_contract_keys(status)
    assert set(health) == set(status) == TOP_KEYS
    assert health["pipeline"] == "off"
    assert healthz["nlp_degraded"] is False


def test_status_notes_carry_nlp_degradation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    degraded = {
        "pipeline": "unavailable", "pipeline_error": "RuntimeError: no model",
        "sentiment": {"requested": "auto", "active": None, "fallback": False, "fallback_reason": None},
        "learned": {"state": "disabled", "model": None, "embed_model": None, "error": None},
        "degraded": True,
        "reasons": [{"code": "pipeline_unavailable", "message": "news pipeline unavailable: RuntimeError: no model"}],
    }
    monkeypatch.setattr(MarketsService, "nlp_status", lambda self: degraded)
    app = create_app(_settings(tmp_path), start_runner=False, collectors=[])
    with TestClient(app) as client:
        body = client.get("/v1/markets/status").json()
    assert body["meta"]["nlp"] == degraded
    assert "nlp: news pipeline unavailable: RuntimeError: no model" in body["meta"]["notes"]
