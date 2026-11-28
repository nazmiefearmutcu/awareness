from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest

from awareness.markets.ml.heads import HeadMetadata, SoftmaxHead, evaluate, fit_softmax, stratified_split

CLASSES = ["alpha", "beta", "gamma"]


def _meta(dim: int = 8, classes: list[str] | None = None) -> HeadMetadata:
    return HeadMetadata(
        name="relevance",
        classes=list(classes or CLASSES),
        embed_model="intfloat/multilingual-e5-small",
        dim=dim,
        label_set_version="v1",
        trained_at=datetime.now(UTC).isoformat(),
    )


def _blobs(seed: int = 0, per_class: int = 60, dim: int = 8):
    rng = np.random.default_rng(seed)
    centers = np.zeros((3, dim))
    centers[0, 0] = 4.0
    centers[1, 1] = 4.0
    centers[2, 2] = -4.0
    xs, ys = [], []
    for c, name in enumerate(CLASSES):
        xs.append(centers[c] + rng.normal(0.0, 1.0, size=(per_class, dim)))
        ys.extend([name] * per_class)
    return np.vstack(xs), ys


def test_fit_separable_blobs_reaches_high_accuracy():
    x, y = _blobs()
    weights, bias = fit_softmax(x, y, CLASSES)
    head = SoftmaxHead(weights, bias, _meta())
    result = evaluate(head, x, y)
    assert result["accuracy"] >= 0.95


def test_fit_is_deterministic_for_seed():
    x, y = _blobs()
    w1, b1 = fit_softmax(x, y, CLASSES, seed=7)
    w2, b2 = fit_softmax(x, y, CLASSES, seed=7)
    assert np.array_equal(w1, w2) and np.array_equal(b1, b2)


def test_predict_proba_rows_sum_to_one_and_stable_for_large_logits():
    weights = np.full((8, 3), 500.0)
    head = SoftmaxHead(weights, np.zeros(3), _meta())
    x = np.ones((4, 8))
    probs = head.predict_proba(x)
    assert probs.shape == (4, 3)
    assert np.allclose(probs.sum(axis=1), 1.0)
    assert np.all(np.isfinite(probs))


def test_predict_returns_class_names():
    x, y = _blobs()
    head = SoftmaxHead(*fit_softmax(x, y, CLASSES), _meta())
    preds = head.predict(x[:5])
    assert len(preds) == 5 and all(p in CLASSES for p in preds)


def test_save_load_round_trip_identical_probabilities(tmp_path):
    x, y = _blobs()
    head = SoftmaxHead(*fit_softmax(x, y, CLASSES), _meta())
    base = tmp_path / "relevance_v1"
    head.save(base)
    assert (tmp_path / "relevance_v1.npz").exists()
    assert (tmp_path / "relevance_v1.json").exists()
    loaded = SoftmaxHead.load(base)
    assert np.array_equal(head.predict_proba(x), loaded.predict_proba(x))
    assert loaded.meta == head.meta


def test_load_rejects_mismatched_shapes(tmp_path):
    head = SoftmaxHead(np.zeros((8, 3)), np.zeros(3), _meta())
    base = tmp_path / "bad"
    head.save(base)
    meta = json.loads((tmp_path / "bad.json").read_text(encoding="utf-8"))
    meta["dim"] = 5  # metadata disagrees with stored weights
    (tmp_path / "bad.json").write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValueError):
        SoftmaxHead.load(base)


def test_constructor_rejects_bad_bias_shape():
    with pytest.raises(ValueError):
        SoftmaxHead(np.zeros((8, 3)), np.zeros(2), _meta())


def test_load_rejects_missing_metadata(tmp_path):
    head = SoftmaxHead(np.zeros((8, 3)), np.zeros(3), _meta())
    base = tmp_path / "nometa"
    head.save(base)
    (tmp_path / "nometa.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        SoftmaxHead.load(base)


def test_evaluate_hand_computed_example():
    # Two classes, weights chosen so predictions are fully controlled by the sign of x[0].
    weights = np.zeros((1, 2))
    weights[0, 0] = -1.0
    weights[0, 1] = 1.0
    head = SoftmaxHead(
        weights,
        np.zeros(2),
        HeadMetadata(
            name="t",
            classes=["neg", "pos"],
            embed_model="m",
            dim=1,
            label_set_version="v1",
            trained_at="now",
        ),
    )
    x = np.array([[-1.0], [-1.0], [-1.0], [1.0], [1.0], [1.0]])
    y = ["neg", "neg", "pos", "pos", "pos", "neg"]
    # predictions: neg, neg, neg, pos, pos, pos
    result = evaluate(head, x, y)
    assert result["accuracy"] == pytest.approx(4 / 6)
    assert result["confusion"] == [[2, 1], [1, 2]]
    neg = result["per_class"]["neg"]
    assert neg["precision"] == pytest.approx(2 / 3)
    assert neg["recall"] == pytest.approx(2 / 3)
    assert neg["f1"] == pytest.approx(2 / 3)
    assert neg["support"] == 3
    pos = result["per_class"]["pos"]
    assert pos["precision"] == pytest.approx(2 / 3)
    assert pos["recall"] == pytest.approx(2 / 3)
    assert result["macro_f1"] == pytest.approx(2 / 3)
    assert head.meta.metrics == result


def test_evaluate_rejects_empty_input():
    head = SoftmaxHead(np.zeros((8, 3)), np.zeros(3), _meta())
    with pytest.raises(ValueError):
        evaluate(head, np.zeros((0, 8)), [])


def test_stratified_split_keeps_every_class_in_both_splits():
    y = ["a"] * 40 + ["b"] * 20 + ["c"] * 10
    train, test = stratified_split(y, test_fraction=0.15, seed=3)
    assert sorted(train + test) == list(range(len(y)))
    assert not set(train) & set(test)
    assert {y[i] for i in train} == {"a", "b", "c"}
    assert {y[i] for i in test} == {"a", "b", "c"}
    assert abs(len(test) / len(y) - 0.15) <= 0.03


def test_stratified_split_is_deterministic():
    y = ["a"] * 30 + ["b"] * 30
    assert stratified_split(y, seed=1) == stratified_split(y, seed=1)
