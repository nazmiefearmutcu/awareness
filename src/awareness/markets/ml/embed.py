"""Local sentence-embedding runtime (multilingual-e5, mean pooling, L2-normalised output).

The model is never loaded at import or construction time. ``Embedder.load`` first tries the local
Hugging Face cache (``local_files_only=True``) and only downloads when ``local_only`` is False.
"""

from __future__ import annotations

import re
import threading
from functools import cache
from typing import Any, Literal

import numpy as np

DEFAULT_MODEL = "intfloat/multilingual-e5-small"  # 384-d, EN + TR + ~90 languages

_WHITESPACE = re.compile(r"\s+")


class EmbedderUnavailable(RuntimeError):
    """The embedding model could not be loaded (not cached and download failed or disabled)."""


def _load_components(model_name: str, local_only: bool) -> tuple[Any, Any]:
    """Return ``(tokenizer, model)`` for ``model_name``. Local cache first, then download unless local_only."""
    from transformers import AutoModel, AutoTokenizer  # imported lazily: heavy dependency

    try:
        tokenizer = AutoTokenizer.from_pretrained(model_name, local_files_only=True)
        model = AutoModel.from_pretrained(model_name, local_files_only=True)
    except Exception as local_exc:
        if local_only:
            raise EmbedderUnavailable(
                f"embedding model {model_name!r} is not in the local cache and local_only=True: {local_exc}"
            ) from local_exc
        try:
            tokenizer = AutoTokenizer.from_pretrained(model_name)
            model = AutoModel.from_pretrained(model_name)
        except Exception as download_exc:
            raise EmbedderUnavailable(
                f"embedding model {model_name!r} unavailable (local cache miss: {local_exc}; "
                f"download failed: {download_exc})"
            ) from download_exc
    model.eval()
    return tokenizer, model


class Embedder:
    """Lazy, thread-safe multilingual-e5 embedder. Construction does not touch the model."""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        *,
        batch_size: int = 32,
        max_length: int = 256,
        local_only: bool = False,
        device: str = "cpu",
    ) -> None:
        self._model_name = model_name
        self._batch_size = max(1, int(batch_size))
        self._max_length = max(1, int(max_length))
        self._local_only = local_only
        self._device = device
        self._lock = threading.Lock()
        self._tokenizer: Any = None
        self._model: Any = None
        self._dim: int | None = None

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dim(self) -> int:
        """Embedding width. Known only after ``load``; the default model is 384."""
        if self._dim is None:
            self.load()
        assert self._dim is not None
        return self._dim

    def load(self) -> None:
        """Load tokenizer and model once. Idempotent and thread-safe. Raises EmbedderUnavailable."""
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            tokenizer, model = _load_components(self._model_name, self._local_only)
            try:
                model.to(self._device)
                hidden = int(model.config.hidden_size)
            except Exception as exc:
                raise EmbedderUnavailable(
                    f"embedding model {self._model_name!r} failed to initialise: {exc}"
                ) from exc
            self._tokenizer = tokenizer
            self._dim = hidden
            self._model = model

    def embed(self, texts: list[str], *, kind: Literal["query", "passage"] = "query") -> np.ndarray:
        """Return float32 array (n, dim) of L2-normalised embeddings with the e5 ``kind`` prefix."""
        if kind not in ("query", "passage"):
            raise ValueError(f"kind must be 'query' or 'passage', got {kind!r}")
        self.load()
        assert self._dim is not None
        if not texts:
            return np.zeros((0, self._dim), dtype=np.float32)

        import torch

        prefix = f"{kind}: "
        cleaned = [prefix + _WHITESPACE.sub(" ", str(t)).strip() for t in texts]
        chunks: list[np.ndarray] = []
        with torch.no_grad():
            for start in range(0, len(cleaned), self._batch_size):
                batch = cleaned[start : start + self._batch_size]
                enc = self._tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self._max_length,
                    return_tensors="pt",
                )
                enc = {k: v.to(self._device) for k, v in enc.items()}
                out = self._model(**enc)
                hidden_states = out.last_hidden_state
                mask = enc["attention_mask"].unsqueeze(-1).to(hidden_states.dtype)
                summed = (hidden_states * mask).sum(dim=1)
                counts = mask.sum(dim=1).clamp(min=1e-9)
                pooled = (summed / counts).to(torch.float32).cpu().numpy()
                chunks.append(pooled)

        matrix = np.concatenate(chunks, axis=0).astype(np.float32, copy=False)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (matrix / norms).astype(np.float32, copy=False)


@cache
def _cached_embedder(model_name: str) -> Embedder:
    return Embedder(model_name)


def get_embedder(model_name: str = DEFAULT_MODEL) -> Embedder:
    """Process-wide cached Embedder per model name (not loaded until first use)."""
    return _cached_embedder(model_name)


def cosine(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Cosine similarity matrix for L2-normalised rows: ``a @ b.T``."""
    return np.asarray(a) @ np.asarray(b).T
