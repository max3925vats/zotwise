"""Synthetic training sets for the learned fit's tests: features that carry signal, vectors near a centre per
class, no store or embedder."""

from typing import Optional

import numpy as np

from zotwise.discovery.feeds import BUILT
from zotwise.discovery.fit.data import TrainingSet


def synthetic(n_pos: int = 120, n_neg: int = 120, seed: int = 1, neg_weight: float = 0.5,
              weights: Optional[np.ndarray] = None) -> TrainingSet:
    rng = np.random.default_rng(seed)
    n = n_pos + n_neg
    y = np.array([1] * n_pos + [0] * n_neg)
    title_only = rng.random(n) < 0.2
    centres = rng.normal(size=(2, 16))
    vecs = centres[y] + rng.normal(scale=1.5, size=(n, 16))
    base = []
    for i in range(n):
        a = 0.3 + 0.25 * y[i] + rng.normal(scale=0.12)
        feeds = {f"feed_{f}": int(rng.random() < (0.5 if f == "journal" else 0.15)) for f in BUILT}
        base.append({"a": a, "p": 0.5 * a + rng.normal(scale=0.1), "cites": float(np.log1p(rng.poisson(1 + y[i]))),
                     **feeds, "title_only": int(title_only[i])})
    w = weights if weights is not None else np.where(y == 1, 1.0, neg_weight)
    dup = np.eye(n, dtype=bool)
    return TrainingSet(ids=np.arange(1, n + 1), y=y, w=w, sources=["s"] * n, title_only=title_only, base=base,
                       vecs=vecs, dup=dup)
