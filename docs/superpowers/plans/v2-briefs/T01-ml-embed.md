# T01 — Local embedding runtime and softmax heads

Spec §3 (ML runtime), §4.4, §4.5, §4.6. Other tasks and the news pipeline build on this API, so the
signatures below are binding.

## Files
- Create `src/awareness/markets/ml/embed.py`
- Create `src/awareness/markets/ml/heads.py`
- Create `tests/markets/v2/test_ml_embed.py`, `tests/markets/v2/test_ml_heads.py`
- (`src/awareness/markets/ml/__init__.py` already exists; do not change it.)

## `ml/embed.py`
```python
DEFAULT_MODEL = "intfloat/multilingual-e5-small"   # 384-d, EN+TR+90 languages
class EmbedderUnavailable(RuntimeError): ...
class Embedder:
    def __init__(self, model_name: str = DEFAULT_MODEL, *, batch_size: int = 32, max_length: int = 256,
                 local_only: bool = False, device: str = "cpu") -> None   # does NOT load the model
    @property
    def model_name(self) -> str
    @property
    def dim(self) -> int                       # 384 for the default; read from the model config after load
    def load(self) -> None                     # idempotent; local cache first (local_files_only=True), then download
                                               # unless local_only; raises EmbedderUnavailable with the cause
    def embed(self, texts: list[str], *, kind: Literal["query", "passage"] = "query") -> numpy.ndarray
        # shape (n, dim), float32, L2-normalised rows; e5 needs the prefix "query: " / "passage: " on each text;
        # empty list -> array of shape (0, dim); texts are whitespace-normalised and truncated to max_length tokens;
        # batched by batch_size; torch.no_grad(); mean pooling over the attention mask.
def get_embedder(model_name: str = DEFAULT_MODEL) -> Embedder   # process-wide cached instance per model name (lru_cache)
def cosine(a: numpy.ndarray, b: numpy.ndarray) -> numpy.ndarray  # rows already normalised: a @ b.T
```
- Use `transformers.AutoTokenizer` / `AutoModel`; thread-safe load (a `threading.Lock`).
- `torch.set_num_threads` must NOT be changed globally.

## `ml/heads.py` — multinomial logistic regression in numpy
```python
@dataclass
class HeadMetadata:
    name: str                 # e.g. "relevance"
    classes: list[str]
    embed_model: str
    dim: int
    label_set_version: str
    trained_at: str           # ISO UTC
    metrics: dict[str, Any]   # filled by evaluate(): accuracy, macro_f1, per_class {precision, recall, f1, support}
    notes: str = ""
class SoftmaxHead:
    def __init__(self, weights: np.ndarray, bias: np.ndarray, meta: HeadMetadata) -> None  # weights (dim, k)
    def predict_proba(self, x: np.ndarray) -> np.ndarray     # (n, k), rows sum to 1; stable softmax
    def predict(self, x: np.ndarray) -> list[str]
    def save(self, path_without_suffix: Path) -> None        # writes <path>.npz (weights, bias) and <path>.json (metadata)
    @classmethod
    def load(cls, path_without_suffix: Path) -> "SoftmaxHead"  # validates shapes vs metadata; raises ValueError
def fit_softmax(x: np.ndarray, y: list[str], classes: list[str], *, l2: float = 1e-3, epochs: int = 400,
                lr: float = 0.5, class_weight: Literal["balanced"] | None = "balanced", seed: int = 0) -> tuple[np.ndarray, np.ndarray]
    # full-batch gradient descent on weighted cross-entropy + L2; deterministic for a given seed
def evaluate(head: SoftmaxHead, x: np.ndarray, y: list[str]) -> dict[str, Any]   # accuracy, macro_f1, per_class, confusion
def stratified_split(y: list[str], test_fraction: float = 0.15, seed: int = 0) -> tuple[list[int], list[int]]
```

## Tests (no network, no model download)
- heads: fit on a synthetic separable dataset (3 classes, gaussian blobs in 8-d) reaches accuracy ≥ 0.95;
  save/load round trip gives identical probabilities; load rejects mismatched shapes; evaluate metrics correct on a
  hand-computed tiny example; stratified_split keeps every class in both splits.
- embed: test with a tiny fake model/tokenizer injected through monkeypatching the loader (structure your code so
  `_load_components(model_name, local_only)` returns `(tokenizer, model)` and can be patched) — verify prefixes,
  normalisation (row norms ≈ 1), batching, empty input, EmbedderUnavailable propagation.
- One optional test marked `@pytest.mark.skipif(not cached)` that runs the real model when it is already in the
  local HF cache: "Fed raises rates" vs "Federal Reserve hikes interest rates" cosine > 0.85 and vs
  "Football club wins the cup" < 0.80; a Turkish pair ("Merkez Bankası faizi artırdı" vs "Central bank raised
  interest rates") > 0.80.

## Live step (required)
Download the model into the default Hugging Face cache once:
`PYTHONPATH=src "<python>" -c "from awareness.markets.ml.embed import Embedder; e=Embedder(); e.load(); print(e.dim, e.embed(['test']).shape)"`
(~470 MB from huggingface.co — this download is approved by the owner). Then run the optional real-model test and
report the three cosine values and the embedding throughput (texts/second for 256 headlines on CPU).
