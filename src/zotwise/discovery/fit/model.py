"""The learned fit. The only module that imports
scikit-learn; prediction from stored parameters (`predict`) is plain numpy, so scoring never imports it.

Logistic regression: features standardised, L2, `C` from 13 values 10^-3 to 10^3 chosen by the weighted log
loss over 5 stratified folds with a fixed seed; the out-of-fold probabilities under that `C` set the bar (the
largest threshold at which the weighted out-of-fold recall over positives is at least 0.95); the final model is
refitted on all labels. The label features are recomputed for each fold from the other folds' labels
(data.fold_pool).

The boosted shadow (`HistGradientBoostingClassifier`, default settings, early stopping off, the fold seed) is
fitted inside the same fold loop, on the same features and weights, so the two cannot drift apart. It is never
stored but for its numbers; refitted on all labels in memory, it scores only when it is the configured model.
"""

import logging
from typing import Any, Dict, Tuple

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier  # type: ignore[import-untyped]
from sklearn.linear_model import LogisticRegression  # type: ignore[import-untyped]
from sklearn.model_selection import StratifiedKFold  # type: ignore[import-untyped]

from .data import FEATURES, TrainingSet, fold_pool, full_pool, label_columns, matrix
from .result import (BOOSTED, C_GRID, LOGISTIC, MAX_ITER, N_FOLDS, RECALL_TARGET, SEED, FitError, FitResult,
                     ModelResult, coefficients, fit_id, predict, recall_bar, weighted_log_loss, weighted_recall)

logger = logging.getLogger(__name__)

__all__ = ["BOOSTED", "C_GRID", "LOGISTIC", "MAX_ITER", "N_FOLDS", "RECALL_TARGET", "SEED", "FitError", "FitResult",
           "ModelResult", "coefficients", "fit_id", "fit_models", "predict", "recall_bar", "weighted_recall"]


def _check(ts: TrainingSet) -> None:
    n_pos, n_neg = int((ts.y == 1).sum()), int((ts.y == 0).sum())
    pos_w, neg_w = ts.weights()
    if min(n_pos, n_neg) < N_FOLDS or pos_w <= 0 or neg_w <= 0:
        raise FitError(f"cannot fit: {n_pos} positive and {n_neg} negative labelled candidates with vectors "
                       f"(weight {pos_w:g} and {neg_w:g}); each needs at least {N_FOLDS}")


def _standardise(X: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Column means and scales; a constant column scales by 1 (as scikit-learn's StandardScaler does)."""
    mean = X.mean(axis=0)
    scale = X.std(axis=0)
    return mean, np.where(scale > 0, scale, 1.0)


def _logistic(X: np.ndarray, y: np.ndarray, w: np.ndarray, c: float) -> Dict[str, Any]:
    mean, scale = _standardise(X)
    model = LogisticRegression(C=float(c), solver="lbfgs", max_iter=MAX_ITER)
    model.fit((X - mean) / scale, y, sample_weight=w)
    return {"features": list(FEATURES), "mean": mean.tolist(), "scale": scale.tolist(),
            "coef": model.coef_[0].tolist(), "intercept": float(model.intercept_[0]), "c": float(c)}


def _boosted(X: np.ndarray, y: np.ndarray, w: np.ndarray) -> Any:
    model = HistGradientBoostingClassifier(random_state=SEED, early_stopping=False)
    model.fit(X, y, sample_weight=w)
    return model


def _loss(y: np.ndarray, p: np.ndarray, w: np.ndarray) -> float:
    return weighted_log_loss(y, p, w)


def _result(kind: str, ts: TrainingSet, oof: np.ndarray, **extra: Any) -> ModelResult:
    bar = recall_bar(oof, ts.y, ts.w)
    recall = weighted_recall(oof, ts.y, ts.w, bar) or 0.0
    return ModelResult(kind, oof, _loss(ts.y, oof, ts.w), bar, recall,
                       weighted_recall(oof, ts.y, ts.w, bar, ts.title_only), **extra)


def fit_models(ts: TrainingSet, primary: str = LOGISTIC) -> FitResult:
    """Both models, cross-validated on the same folds, each refitted on all labels.

    Raises:
        FitError: too few labels of a class.
    """
    _check(ts)
    folds = np.zeros(ts.n, dtype=np.int64)
    splitter = StratifiedKFold(n_splits=N_FOLDS, shuffle=True, random_state=SEED)
    splits = list(splitter.split(np.zeros(ts.n), ts.y))
    for k, (_, val) in enumerate(splits):
        folds[val] = k
    by_c = np.zeros((len(C_GRID), ts.n))
    boosted_oof = np.zeros(ts.n)
    for k, (train, val) in enumerate(splits):
        X = matrix(ts, *label_columns(ts, fold_pool(ts, folds, k)))
        for j, c in enumerate(C_GRID):
            by_c[j, val] = predict(_logistic(X[train], ts.y[train], ts.w[train], c), X[val])
        boosted_oof[val] = _boosted(X[train], ts.y[train], ts.w[train]).predict_proba(X[val])[:, 1]
    losses = [_loss(ts.y, by_c[j], ts.w) for j in range(len(C_GRID))]
    best = int(np.argmin(losses))       # the first (smallest C) on a tie
    X_all = matrix(ts, *label_columns(ts, full_pool(ts)))
    params = _logistic(X_all, ts.y, ts.w, C_GRID[best])
    logistic = _result(LOGISTIC, ts, by_c[best], params=params, c=float(C_GRID[best]))
    boosted = _result(BOOSTED, ts, boosted_oof, estimator=_boosted(X_all, ts.y, ts.w))
    if primary == BOOSTED:
        return FitResult(boosted, logistic, folds)
    return FitResult(logistic, boosted, folds)

