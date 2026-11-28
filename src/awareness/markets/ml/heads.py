"""Multinomial logistic regression ("softmax head") in numpy, with metadata and strict load validation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np


@dataclass
class HeadMetadata:
    name: str
    classes: list[str]
    embed_model: str
    dim: int
    label_set_version: str
    trained_at: str
    metrics: dict[str, Any] = field(default_factory=dict)
    notes: str = ""


class SoftmaxHead:
    """Linear softmax classifier. ``weights`` has shape (dim, k); ``bias`` shape (k,)."""

    def __init__(self, weights: np.ndarray, bias: np.ndarray, meta: HeadMetadata) -> None:
        w = np.asarray(weights, dtype=np.float64)
        b = np.asarray(bias, dtype=np.float64)
        k = len(meta.classes)
        if w.ndim != 2:
            raise ValueError(f"weights must be 2-D (dim, k), got shape {w.shape}")
        if w.shape != (meta.dim, k):
            raise ValueError(f"weights shape {w.shape} does not match metadata dim={meta.dim}, classes={k}")
        if b.shape != (k,):
            raise ValueError(f"bias shape {b.shape} does not match {k} classes")
        if k < 2:
            raise ValueError("a softmax head needs at least 2 classes")
        if len(set(meta.classes)) != k:
            raise ValueError("duplicate class names in metadata")
        self.weights = w
        self.bias = b
        self.meta = meta

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        """Return (n, k) probabilities; rows sum to 1. Numerically stable softmax."""
        arr = np.asarray(x, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[1] != self.meta.dim:
            raise ValueError(f"x must be (n, {self.meta.dim}), got {arr.shape}")
        logits = arr @ self.weights + self.bias
        logits -= logits.max(axis=1, keepdims=True)
        exp = np.exp(logits)
        return exp / exp.sum(axis=1, keepdims=True)

    def predict(self, x: np.ndarray) -> list[str]:
        probs = self.predict_proba(x)
        idx = probs.argmax(axis=1)
        return [self.meta.classes[int(i)] for i in idx]

    def save(self, path_without_suffix: Path) -> None:
        base = str(path_without_suffix)
        np.savez(base + ".npz", weights=self.weights, bias=self.bias)
        with open(base + ".json", "w", encoding="utf-8") as fh:
            json.dump(asdict(self.meta), fh, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path_without_suffix: Path) -> SoftmaxHead:
        base = str(path_without_suffix)
        try:
            with open(base + ".json", encoding="utf-8") as fh:
                raw = json.load(fh)
            meta = HeadMetadata(**raw)
        except (OSError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid head metadata at {base}.json: {exc}") from exc
        try:
            with np.load(base + ".npz") as data:
                weights = data["weights"]
                bias = data["bias"]
        except (OSError, KeyError, ValueError) as exc:
            raise ValueError(f"invalid head weights at {base}.npz: {exc}") from exc
        return cls(weights, bias, meta)


def fit_softmax(
    x: np.ndarray,
    y: list[str],
    classes: list[str],
    *,
    l2: float = 1e-3,
    epochs: int = 400,
    lr: float = 0.5,
    class_weight: Literal["balanced"] | None = "balanced",
    seed: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Full-batch gradient descent on weighted cross-entropy + L2. Returns ``(weights (dim,k), bias (k,))``.

    Features are standardised internally for stable optimisation; the returned weights and bias are folded
    back so that ``SoftmaxHead`` can be applied to raw inputs. Deterministic for a given ``seed``.
    """
    features = np.asarray(x, dtype=np.float64)
    if features.ndim != 2 or features.shape[0] == 0:
        raise ValueError("x must be a non-empty (n, dim) array")
    if len(y) != features.shape[0]:
        raise ValueError("x and y have different lengths")
    index = {c: i for i, c in enumerate(classes)}
    if len(index) != len(classes) or len(classes) < 2:
        raise ValueError("classes must be >= 2 unique names")
    try:
        target = np.array([index[label] for label in y], dtype=np.int64)
    except KeyError as exc:
        raise ValueError(f"label {exc.args[0]!r} not in classes") from exc

    n, d = features.shape
    k = len(classes)
    rng = np.random.default_rng(seed)

    mean = features.mean(axis=0)
    scale = features.std(axis=0)
    scale[scale < 1e-12] = 1.0
    z = (features - mean) / scale

    one_hot = np.zeros((n, k), dtype=np.float64)
    one_hot[np.arange(n), target] = 1.0

    counts = np.bincount(target, minlength=k).astype(np.float64)
    if class_weight == "balanced":
        class_w = np.where(counts > 0, n / (k * np.maximum(counts, 1.0)), 0.0)
    elif class_weight is None:
        class_w = np.ones(k, dtype=np.float64)
    else:
        raise ValueError(f"unsupported class_weight {class_weight!r}")
    sample_w = class_w[target]
    total_w = sample_w.sum()

    weights = rng.normal(0.0, 0.01, size=(d, k))
    bias = np.zeros(k, dtype=np.float64)
    for _ in range(epochs):
        logits = z @ weights + bias
        logits -= logits.max(axis=1, keepdims=True)
        exp = np.exp(logits)
        probs = exp / exp.sum(axis=1, keepdims=True)
        grad_logits = (probs - one_hot) * (sample_w / total_w)[:, None]
        grad_w = z.T @ grad_logits + l2 * weights
        grad_b = grad_logits.sum(axis=0)
        weights -= lr * grad_w
        bias -= lr * grad_b

    # Fold standardisation into the parameters: logits = ((x - mean) / scale) @ W + b
    folded_w = weights / scale[:, None]
    folded_b = bias - (mean / scale) @ weights
    return folded_w, folded_b


def evaluate(head: SoftmaxHead, x: np.ndarray, y: list[str]) -> dict[str, Any]:
    """Accuracy, macro F1, per-class precision/recall/F1/support and confusion matrix (rows=true, cols=pred).

    The result is also stored in ``head.meta.metrics``.
    """
    if len(y) == 0:
        raise ValueError("cannot evaluate on an empty set")
    classes = head.meta.classes
    index = {c: i for i, c in enumerate(classes)}
    preds = head.predict(x)
    k = len(classes)
    confusion = np.zeros((k, k), dtype=np.int64)
    for truth, guess in zip(y, preds, strict=True):
        if truth not in index:
            raise ValueError(f"label {truth!r} not in head classes")
        confusion[index[truth], index[guess]] += 1

    per_class: dict[str, dict[str, float]] = {}
    f1_values: list[float] = []
    for i, name in enumerate(classes):
        tp = float(confusion[i, i])
        predicted = float(confusion[:, i].sum())
        support = int(confusion[i, :].sum())
        precision = tp / predicted if predicted > 0 else 0.0
        recall = tp / support if support > 0 else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0.0
        f1_values.append(f1)
        per_class[name] = {"precision": precision, "recall": recall, "f1": f1, "support": support}

    accuracy = float(np.trace(confusion)) / float(confusion.sum())
    result: dict[str, Any] = {
        "accuracy": accuracy,
        "macro_f1": float(np.mean(f1_values)),
        "per_class": per_class,
        "confusion": confusion.tolist(),
        "n": int(confusion.sum()),
    }
    head.meta.metrics = result
    return result


def stratified_split(y: list[str], test_fraction: float = 0.15, seed: int = 0) -> tuple[list[int], list[int]]:
    """Return ``(train_indices, test_indices)``, sorted, keeping class proportions.

    Every class with at least 2 examples appears in both splits. A class with a single example stays in train.
    """
    if not 0.0 < test_fraction < 1.0:
        raise ValueError("test_fraction must be in (0, 1)")
    rng = np.random.default_rng(seed)
    by_class: dict[str, list[int]] = {}
    for i, label in enumerate(y):
        by_class.setdefault(label, []).append(i)

    train: list[int] = []
    test: list[int] = []
    for label in sorted(by_class):
        idx = np.array(by_class[label], dtype=np.int64)
        rng.shuffle(idx)
        n = len(idx)
        if n < 2:
            train.extend(int(i) for i in idx)
            continue
        n_test = min(max(1, round(n * test_fraction)), n - 1)
        test.extend(int(i) for i in idx[:n_test])
        train.extend(int(i) for i in idx[n_test:])
    return sorted(train), sorted(test)
