"""The learned fit's results, its stored model and prediction. Plain numpy: scoring
from stored parameters, the report and the switch rule import this, never scikit-learn (model.py does, and is
imported only where a fit is made)."""

import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .data import FEATURES, TrainingSet

SEED = 20261126
N_FOLDS = 5
C_GRID = np.logspace(-3, 3, 13)
RECALL_TARGET = 0.95
MAX_ITER = 10_000
LOGISTIC, BOOSTED = "logistic", "boosted"


class FitError(ValueError):
    """The labels cannot support a fit (one class missing, or fewer than five of one)."""


@dataclass
class ModelResult:
    """One model's cross-validated numbers and its refit on all labels."""

    kind: str
    oof: np.ndarray                       # out-of-fold probabilities, row order of the training set
    log_loss: float                       # weighted, out of fold
    bar: float
    recall: float                         # weighted, out of fold, at the bar
    recall_title_only: Optional[float]    # the same over title-only positives; None without any
    params: Optional[Dict[str, Any]] = None   # logistic only: the stored model
    c: Optional[float] = None
    estimator: Any = field(default=None, repr=False)   # boosted only: the refit, in memory

    def predict(self, X: np.ndarray) -> np.ndarray:
        if self.params is not None:
            return predict(self.params, X)
        return np.asarray(self.estimator.predict_proba(X)[:, 1], dtype=np.float64)

    def numbers(self) -> Dict[str, Any]:
        return {"model_kind": self.kind, "log_loss": round(self.log_loss, 6), "bar": round(self.bar, 6),
                "recall": round(self.recall, 6), "recall_title_only": _round(self.recall_title_only)}


@dataclass
class FitResult:
    primary: ModelResult      # the configured model: its bar and numbers drive the switch rule
    shadow: ModelResult       # the other one, logged only
    folds: np.ndarray         # fold index of each training row


def _round(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 6)


def _by_name(params: Dict[str, Any], X: np.ndarray, names: Sequence[str]) -> np.ndarray:
    """X's columns (in `names` order) rearranged to the model's stored feature order. A model stored before a feed
    was added never saw that feed's flag, so the flag is left out; a stored feature the current list lacks (a feed
    since removed) reads 0."""
    stored = params.get("features")
    if not stored or list(stored) == list(names):
        return X
    at = {n: i for i, n in enumerate(names)}
    zero = np.zeros(X.shape[0])
    return np.column_stack([X[:, at[n]] if n in at else zero for n in stored]).reshape(X.shape[0], len(stored))


def predict(params: Dict[str, Any], X: np.ndarray, names: Sequence[str] = FEATURES) -> np.ndarray:
    """The logistic model's probabilities from its stored parameters: sigmoid of the standardised dot product.
    `X` is in `names` order (FEATURES); the columns are matched to the model by feature name."""
    mean, scale = np.asarray(params["mean"]), np.asarray(params["scale"])
    X = _by_name(params, np.asarray(X, dtype=np.float64), names)
    z = ((X - mean) / scale) @ np.asarray(params["coef"]) + float(params["intercept"])
    return 1.0 / (1.0 + np.exp(-z))

def recall_bar(p: np.ndarray, y: np.ndarray, w: np.ndarray, target: float = RECALL_TARGET) -> float:
    """The largest threshold t at which the weighted share of positives with p >= t is at least `target`."""
    pos = np.flatnonzero(y == 1)
    order = pos[np.argsort(-p[pos], kind="stable")]
    reached = np.cumsum(w[order]) >= target * w[pos].sum() - 1e-12
    return float(p[order[int(np.argmax(reached))]])


def weighted_recall(p: np.ndarray, y: np.ndarray, w: np.ndarray, bar: float,
                    mask: Optional[np.ndarray] = None) -> Optional[float]:
    pos = (y == 1) if mask is None else ((y == 1) & mask)
    total = float(w[pos].sum())
    return None if total <= 0 else float(w[pos & (p >= bar)].sum()) / total

def fit_id(day: date, ts: TrainingSet, base_version: str, model_kind: str = LOGISTIC) -> str:
    """`learned-<fit date>-<hash>`: the hash over the sorted (cand_id, label, weight) and the cold version;
    `-gb` when the boosted model is the one in use."""
    labels = sorted((int(i), int(y), float(w)) for i, y, w in zip(ts.ids, ts.y, ts.w))
    text = "\n".join(f"{i}\t{y}\t{w:.6f}" for i, y, w in labels) + f"\n{base_version}"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"learned-{day.isoformat()}-{digest}{'-gb' if model_kind == BOOSTED else ''}"


def coefficients(params: Dict[str, Any]) -> List[Tuple[str, float]]:
    """(feature, standardised coefficient), largest magnitude first."""
    pairs = list(zip(params["features"], params["coef"]))
    return sorted(pairs, key=lambda kv: (-abs(kv[1]), kv[0]))


def weighted_log_loss(y: np.ndarray, p: np.ndarray, w: np.ndarray) -> float:
    """The sample-weighted mean log loss (scikit-learn's log_loss with sample_weight), probabilities clipped."""
    q = np.clip(np.asarray(p, dtype=np.float64), 1e-15, 1 - 1e-15)
    losses = -(y * np.log(q) + (1 - y) * np.log(1 - q))
    return float((w * losses).sum() / w.sum())
