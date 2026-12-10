"""The prefilter's arithmetic: cosine similarities, top-k means, the
leave-one-out library bar, centering and the cold model version. Pure numpy; nothing here reads a store or
a cache.

Centering (the `centered` cut): each vector is scaled to length 1, the mean of its kind is subtracted, and
top_k_to's own scaling renormalises it. The mean is the mean of length 1 vectors, so it is the centre of the
points cosine compares, whatever lengths the model gives.

Similarities against the library are taken in chunks of candidates, so a backlog of tens of thousands of
candidates against 1,174 library vectors never builds the whole matrix at once.
"""

import hashlib
from datetime import date
from typing import Iterable, Optional

import numpy as np

TOP_A = 5                 # a(x), p(x): mean of the 5 highest similarities
TOP_LABEL = 3             # s_pos(x), s_neg(x): mean of the 3 highest
MIN_LABELS = 3            # a label set smaller than this gives 0
DUPLICATE_COSINE = 0.995  # the leave-one-out bar ignores vectors this close (a duplicate Zotero item)
BAR_PERCENTILE = 5.0
CHUNK = 2048


def unit_rows(m: np.ndarray) -> np.ndarray:
    """Rows scaled to length 1; an all-zero row stays zero (similarity 0 to everything)."""
    m = np.asarray(m, dtype=np.float64)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return np.divide(m, norms, out=np.zeros_like(m), where=norms > 0)


def top_k_mean(sims: np.ndarray, k: int) -> np.ndarray:
    """Per row, the mean of its k largest finite values (fewer when the row has fewer); NaN for a row with
    none. Masked entries are -inf."""
    rows, cols = sims.shape
    if rows == 0:
        return np.zeros(0)
    if cols == 0:
        return np.full(rows, np.nan)
    kk = min(k, cols)
    top = -np.partition(-sims, kk - 1, axis=1)[:, :kk]
    finite = np.isfinite(top)
    count = finite.sum(axis=1)
    total = np.where(finite, top, 0.0).sum(axis=1)
    return np.divide(total, count, out=np.full(rows, np.nan), where=count > 0)


def top_k_to(x: np.ndarray, ref: np.ndarray, k: int, empty: float = 0.0) -> np.ndarray:
    """For each row of x, the mean of its k highest cosine similarities to the rows of ref; `empty` when
    ref has no rows."""
    if x.shape[0] == 0:
        return np.zeros(0)
    if ref.size == 0:
        return np.full(x.shape[0], empty)
    ref_u = unit_rows(ref)
    out = np.empty(x.shape[0])
    for start in range(0, x.shape[0], CHUNK):
        part = unit_rows(x[start:start + CHUNK])
        out[start:start + CHUNK] = top_k_mean(part @ ref_u.T, k)
    return out


def top_k_masked(x: np.ndarray, ref: np.ndarray, k: int, drop: np.ndarray, empty: float = 0.0) -> np.ndarray:
    """top_k_to with some pairs left out: `drop[i, j]` True leaves ref row j out for x row i (the learned fit's
    leakage rule). A row with nothing left gets `empty`."""
    if x.shape[0] == 0:
        return np.zeros(0)
    if ref.size == 0:
        return np.full(x.shape[0], empty)
    ref_u = unit_rows(ref)
    out = np.empty(x.shape[0])
    for start in range(0, x.shape[0], CHUNK):
        sims = unit_rows(x[start:start + CHUNK]) @ ref_u.T
        sims[drop[start:start + CHUNK]] = -np.inf
        out[start:start + CHUNK] = top_k_mean(sims, k)
    return np.where(np.isfinite(out), out, empty)


def duplicates(x: np.ndarray, ref: np.ndarray, duplicate: float = DUPLICATE_COSINE) -> np.ndarray:
    """x rows by ref rows: True where the raw cosine is `duplicate` or more (the bar's duplicate rule)."""
    if x.shape[0] == 0 or ref.size == 0:
        return np.zeros((x.shape[0], ref.shape[0] if ref.ndim == 2 else 0), dtype=bool)
    return (unit_rows(x) @ unit_rows(ref).T) >= duplicate


def label_similarity(x: np.ndarray, labelled: np.ndarray, k: int = TOP_LABEL, minimum: int = MIN_LABELS) -> np.ndarray:
    """s_pos or s_neg: the top-k mean to a label set, 0 for every candidate while the set is smaller than
    `minimum`. The learned fit only feeds this its labels."""
    if labelled.size == 0 or labelled.shape[0] < minimum:
        return np.zeros(x.shape[0])
    return top_k_to(x, labelled, k)


def center(m: np.ndarray, mean: Optional[np.ndarray]) -> np.ndarray:
    """Rows scaled to length 1 less `mean` (not renormalised here: every similarity scales its rows);
    the rows unchanged when `mean` is None or there are no rows."""
    if mean is None or m.size == 0:
        return m
    return unit_rows(m) - mean


def mean_of(*parts: np.ndarray) -> Optional[np.ndarray]:
    """The mean of the length 1 rows of every non-empty part; None when there are none."""
    rows = [unit_rows(p) for p in parts if p.size]
    return np.vstack(rows).mean(axis=0) if rows else None


def means_hash(title_abstract: Optional[np.ndarray], title_only: Optional[np.ndarray]) -> str:
    """First 8 hex of the sha256 of both means, rounded to 6 places so float noise does not move it."""
    h = hashlib.sha256()
    for kind, mean in (("ta", title_abstract), ("t", title_only)):
        h.update(kind.encode("utf-8"))
        if mean is not None:
            h.update(np.round(np.asarray(mean, dtype=np.float64), 6).astype("<f8").tobytes())
    return h.hexdigest()[:8]


def leave_one_out(m: np.ndarray, k: int = TOP_A, duplicate: float = DUPLICATE_COSINE,
                  mean: Optional[np.ndarray] = None) -> np.ndarray:
    """a() of each library vector against the others of its kind: itself and every vector with cosine
    `duplicate` or more to it are left out, so a duplicate item does not score its twin. NaN for a vector
    with nothing left to compare against. With `mean` the similarities are of centered vectors; the
    duplicate test stays on the raw ones."""
    if m.shape[0] == 0:
        return np.zeros(0)
    u = unit_rows(m)
    raw = u @ u.T
    mask = raw >= duplicate
    np.fill_diagonal(mask, True)
    sims = raw if mean is None else unit_rows(center(m, mean)) @ unit_rows(center(m, mean)).T
    sims[mask] = -np.inf
    return top_k_mean(sims, k)


def percentile(values: np.ndarray, q: float) -> Optional[float]:
    """numpy's default (linear) percentile over the finite values; None when there are none."""
    finite = values[np.isfinite(values)]
    return float(np.percentile(finite, q)) if finite.size else None


def keys_hash(title_abstract_shas: Iterable[str], title_only_shas: Iterable[str]) -> str:
    """First 8 hex of the sha256 of the sorted library vector keys of both kinds (the cache keys, each
    prefixed by its kind so the kinds stay apart)."""
    keys = sorted([f"ta:{s}" for s in title_abstract_shas] + [f"t:{s}" for s in title_only_shas])
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()[:8]


def cold_version(day: date, digest: str, means_digest: Optional[str] = None) -> str:
    """`cold-<date>-<hash>`; with the `centered` cut on, `-c<hash of the means>` follows."""
    base = f"cold-{day.isoformat()}-{digest}"
    return base if means_digest is None else f"{base}-c{means_digest}"
