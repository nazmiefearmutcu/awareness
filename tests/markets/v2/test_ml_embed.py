from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest
import torch
from torch import nn

from awareness.markets.ml import embed as embed_mod
from awareness.markets.ml.embed import DEFAULT_MODEL, Embedder, EmbedderUnavailable, cosine, get_embedder

DIM = 4
PAD = 0


class FakeTokenizer:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, texts, *, padding, truncation, max_length, return_tensors):
        assert return_tensors == "pt" and padding and truncation
        self.calls.append({"texts": list(texts), "max_length": max_length})
        rows = []
        for text in texts:
            tokens = text.split()[:max_length]
            rows.append([(sum(ord(c) for c in tok) % 50) + 1 for tok in tokens] or [PAD])
        longest = max(len(r) for r in rows)
        ids = torch.full((len(rows), longest), PAD, dtype=torch.long)
        mask = torch.zeros((len(rows), longest), dtype=torch.long)
        for i, r in enumerate(rows):
            ids[i, : len(r)] = torch.tensor(r)
            mask[i, : len(r)] = 1
        return {"input_ids": ids, "attention_mask": mask}


class _Out:
    def __init__(self, hidden):
        self.last_hidden_state = hidden


class FakeModel(nn.Module):
    def __init__(self) -> None:
        super().__init__()
        gen = torch.Generator().manual_seed(0)
        self.table = nn.Parameter(torch.randn(51, DIM, generator=gen), requires_grad=False)
        self.config = type("Cfg", (), {"hidden_size": DIM})()
        self.forward_calls = 0

    def forward(self, input_ids, attention_mask):
        self.forward_calls += 1
        hidden = self.table[input_ids]
        # Padding positions carry garbage; pooling must ignore them.
        hidden = hidden + (1 - attention_mask).unsqueeze(-1).float() * 1000.0
        return _Out(hidden)


@pytest.fixture
def fake(monkeypatch):
    tok = FakeTokenizer()
    model = FakeModel()
    monkeypatch.setattr(embed_mod, "_load_components", lambda name, local_only: (tok, model))
    return tok, model


def test_construction_does_not_load_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not load at construction")

    monkeypatch.setattr(embed_mod, "_load_components", boom)
    e = Embedder(batch_size=8, max_length=64)
    assert e.model_name == DEFAULT_MODEL
    assert e.model_name == "intfloat/multilingual-e5-small"


def test_embed_shape_dtype_and_unit_norm(fake):
    e = Embedder()
    out = e.embed(["fed raises rates", "football club wins the cup"])
    assert out.shape == (2, DIM)
    assert out.dtype == np.float32
    assert np.allclose(np.linalg.norm(out, axis=1), 1.0, atol=1e-5)
    assert e.dim == DIM


def test_query_and_passage_prefixes(fake):
    tok, _ = fake
    e = Embedder()
    e.embed(["hello world"])
    e.embed(["hello world"], kind="passage")
    assert tok.calls[0]["texts"] == ["query: hello world"]
    assert tok.calls[1]["texts"] == ["passage: hello world"]


def test_invalid_kind_rejected(fake):
    with pytest.raises(ValueError):
        Embedder().embed(["x"], kind="document")  # type: ignore[arg-type]


def test_whitespace_normalised_and_truncation_passed(fake):
    tok, _ = fake
    e = Embedder(max_length=7)
    e.embed(["  Fed \n\t raises   rates  "])
    assert tok.calls[0]["texts"] == ["query: Fed raises rates"]
    assert tok.calls[0]["max_length"] == 7


def test_empty_input_returns_zero_rows(fake):
    out = Embedder().embed([])
    assert out.shape == (0, DIM)
    assert out.dtype == np.float32


def test_batching_splits_by_batch_size(fake):
    tok, model = fake
    e = Embedder(batch_size=2)
    texts = [f"headline number {i}" for i in range(5)]
    out = e.embed(texts)
    assert out.shape == (5, DIM)
    assert model.forward_calls == 3
    assert [len(c["texts"]) for c in tok.calls] == [2, 2, 1]


def test_batched_result_equals_single_result_and_ignores_padding(fake):
    e = Embedder(batch_size=32)
    single = e.embed(["short"])
    together = e.embed(["short", "a much longer headline with many more words"])
    assert np.allclose(single[0], together[0], atol=1e-6)


def test_embedding_is_deterministic(fake):
    e = Embedder()
    a = e.embed(["same text"])
    b = e.embed(["same text"])
    assert np.array_equal(a, b)


def test_load_is_idempotent(monkeypatch):
    calls = {"n": 0}
    tok, model = FakeTokenizer(), FakeModel()

    def loader(name, local_only):
        calls["n"] += 1
        return tok, model

    monkeypatch.setattr(embed_mod, "_load_components", loader)
    e = Embedder()
    e.load()
    e.load()
    e.embed(["x"])
    assert calls["n"] == 1


def test_unavailable_propagates_from_load_and_embed(monkeypatch):
    def fail(name, local_only):
        raise EmbedderUnavailable("no cache and download blocked")

    monkeypatch.setattr(embed_mod, "_load_components", fail)
    e = Embedder()
    with pytest.raises(EmbedderUnavailable, match="download blocked"):
        e.load()
    with pytest.raises(EmbedderUnavailable):
        e.embed(["x"])
    with pytest.raises(EmbedderUnavailable):
        _ = e.dim


def test_local_only_without_cache_raises_embedder_unavailable():
    e = Embedder("awareness-test-org/definitely-not-a-cached-model", local_only=True)
    with pytest.raises(EmbedderUnavailable):
        e.load()


def test_get_embedder_is_process_cached():
    assert get_embedder() is get_embedder()
    assert get_embedder(DEFAULT_MODEL) is get_embedder()
    assert get_embedder("other/model-a") is not get_embedder("other/model-b")


def test_cosine_of_normalised_rows_is_dot_product():
    a = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    b = np.array([[0.6, 0.8]], dtype=np.float32)
    sims = cosine(a, b)
    assert sims.shape == (2, 1)
    assert sims[0, 0] == pytest.approx(0.6)
    assert sims[1, 0] == pytest.approx(0.8)


def _hf_cache_dir() -> Path:
    hub = os.environ.get("HF_HUB_CACHE")
    if not hub and os.environ.get("HF_HOME"):
        hub = str(Path(os.environ["HF_HOME"]) / "hub")
    return Path(hub) if hub else Path.home() / ".cache" / "huggingface" / "hub"


_MODEL_CACHED = (_hf_cache_dir() / "models--intfloat--multilingual-e5-small").is_dir()


@pytest.mark.skipif(not _MODEL_CACHED, reason="multilingual-e5-small not in local HF cache")
def test_real_model_semantic_similarity():
    e = Embedder(local_only=True)
    e.load()
    vecs = e.embed(
        [
            "Fed raises rates",
            "Federal Reserve hikes interest rates",
            "Football club wins the cup",
            "Merkez Bankası faizi artırdı",
            "Central bank raised interest rates",
        ]
    )
    fed_pair = float(cosine(vecs[0:1], vecs[1:2])[0, 0])
    unrelated = float(cosine(vecs[0:1], vecs[2:3])[0, 0])
    turkish_pair = float(cosine(vecs[3:4], vecs[4:5])[0, 0])
    assert fed_pair > 0.85
    assert unrelated < 0.80
    assert turkish_pair > 0.80
