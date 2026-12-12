"""Candidate features for the prefilter: the text a candidate is embedded from,
the extraction profile and label matrices, and a, p, s_pos, s_neg, cites and the feed flags.

Extraction profile vectors (`p`) are read from the related cache only: one not cached is skipped and counted.
With a centered bar every feature uses vectors centered by the mean of their kind.

The learned fit builds its training rows through the same `features`, with
`exclude`: per row, the library item keys `a` and `p` leave out (its own library item), and any library vector
at cosine 0.995 or more is left out too. Its label features come from `pooled_label_similarity`, where each
row sees only the labels its pool allows. Without `exclude` everything is as before (unlabelled scoring).
"""

import math
import sqlite3
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..config import Config
from ..related import cache
from ..related.profile import corpus_profiles
from ..eligibility import corpus_paths
from ..render.errors import RenderError
from ..render.zotero_meta import load_snapshot
from .feeds import BUILT
from .reference import snapshot_reference_keys
from .score import MIN_LABELS, TOP_A, TOP_LABEL, center, duplicates, label_similarity, top_k_masked, top_k_to
from .vectors import LibraryVectors, cached_vectors, text_of


def profile_vectors(cfg: Config) -> Tuple[List[str], np.ndarray, int, int, Optional[str]]:
    """(item keys of the rows, cached extraction profile vectors, profiles, not cached, note). Embeds nothing."""
    try:
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
        # Profiles from the papers in the corpus only: an item whose PDF is missing or changed since its
        # extraction stays out of the corpus.
        profiles = corpus_profiles(corpus_paths(cfg, snapshot), snapshot)
    except (RenderError, OSError) as exc:
        return [], np.zeros((0, 0)), 0, 0, f"extraction profiles unavailable: {exc}"
    # A Reference paper's profile is left out, as its library vectors are (reference.py).
    gone = snapshot_reference_keys(cfg.discovery_reference_collections, cfg.zotero_out_dir / "inventory.json")
    profiles = {k: t for k, t in profiles.items() if k not in gone}
    vectors = cached_vectors(cfg, profiles.values())
    found = [(k, vectors[cache.profile_sha(t)]) for k, t in profiles.items() if cache.profile_sha(t) in vectors]
    matrix = np.vstack([v for _, v in found]) if found else np.zeros((0, 0))
    return [k for k, _ in found], matrix, len(profiles), len(profiles) - len(found), None


def profile_matrix(cfg: Config) -> Tuple[np.ndarray, int, int, Optional[str]]:
    """(cached extraction profile vectors, profiles, not cached, note). Embeds nothing."""
    _, matrix, n, missing, note = profile_vectors(cfg)
    return matrix, n, missing, note


def candidate_text(row: sqlite3.Row, separator: str) -> Optional[str]:
    title = (row["title"] or "").strip()
    if not title:
        return None
    abstract = None if row["title_only"] else (row["abstract"] or "").strip() or None
    return text_of(title, abstract, separator)


def label_matrix(conn: sqlite3.Connection, cfg: Config, label: str, separator: str) -> Tuple[np.ndarray, np.ndarray]:
    """(the labelled candidates' cached vectors, which of them are title only)."""
    rows = conn.execute("SELECT c.* FROM labels l JOIN candidates c USING (cand_id) WHERE l.label = ?",
                        (label,)).fetchall()
    texts = [(bool(r["title_only"]), t) for r, t in ((r, candidate_text(r, separator)) for r in rows) if t]
    vectors = cached_vectors(cfg, [t for _, t in texts])
    found = [(k, vectors[cache.profile_sha(t)]) for k, t in texts if cache.profile_sha(t) in vectors]
    if not found:
        return np.zeros((0, 0)), np.zeros(0, dtype=bool)
    return np.vstack([v for _, v in found]), np.array([k for k, _ in found])


Means = Optional[Tuple[Optional[np.ndarray], Optional[np.ndarray]]]


def _by_kind(m: np.ndarray, title_only: np.ndarray, means: Means) -> np.ndarray:
    """Each row centered by the mean of its kind; unchanged without means."""
    if means is None or m.size == 0:
        return m
    out = np.empty_like(m, dtype=np.float64)
    for mask, mean in ((~title_only, means[0]), (title_only, means[1])):
        if mask.any():
            out[mask] = center(m[mask], mean) if mean is not None else m[mask]
    return out


def a_scores(vecs: np.ndarray, title_only: np.ndarray, lib: LibraryVectors, means: Means = None) -> np.ndarray:
    """a(x): each kind against the library vectors of its kind, centered when `means` is given."""
    a = np.zeros(vecs.shape[0])
    x = _by_kind(vecs, title_only, means)
    for mask, ref, k in ((~title_only, lib.title_abstract, 0), (title_only, lib.title_only, 1)):
        if mask.any():
            a[mask] = top_k_to(x[mask], ref if means is None else center(ref, means[k]), TOP_A)
    return a


def _drop(vecs: np.ndarray, ref: np.ndarray, ref_keys: Sequence[str],
          exclude: Sequence[AbstractSet[str]]) -> np.ndarray:
    """Rows by ref rows: True for the row's own library items and any ref vector at cosine 0.995 or more."""
    drop = duplicates(vecs, ref)
    for i, keys in enumerate(exclude):
        if keys:
            drop[i] |= np.array([k in keys for k in ref_keys], dtype=bool)
    return drop


def _a_excluding(vecs: np.ndarray, title_only: np.ndarray, lib: LibraryVectors, means: Means,
                 exclude: Sequence[AbstractSet[str]]) -> np.ndarray:
    a = np.zeros(vecs.shape[0])
    x = _by_kind(vecs, title_only, means)
    for mask, ref, keys, k in ((~title_only, lib.title_abstract, lib.title_abstract_keys, 0),
                               (title_only, lib.title_only, lib.title_only_keys, 1)):
        if mask.any():
            rows = [e for e, m in zip(exclude, mask) if m]
            drop = _drop(vecs[mask], ref, keys, rows)
            a[mask] = top_k_masked(x[mask], ref if means is None else center(ref, means[k]), TOP_A, drop)
    return a


def _p_excluding(vecs: np.ndarray, profiles: np.ndarray, profile_keys: Sequence[str], means: Means,
                 exclude: Sequence[AbstractSet[str]]) -> np.ndarray:
    drop = _drop(vecs, profiles, profile_keys, exclude)
    if means is None:
        return top_k_masked(vecs, profiles, TOP_A, drop)
    return top_k_masked(center(vecs, means[0]), center(profiles, means[0]), TOP_A, drop)


def pooled_label_similarity(vecs: np.ndarray, title_only: np.ndarray, allowed: np.ndarray, means: Means = None,
                            k: int = TOP_LABEL, minimum: int = MIN_LABELS) -> np.ndarray:
    """s_pos or s_neg for the learned fit's rows against labelled rows of the same set (`vecs`, columns of
    `allowed`): row i sees only the columns `allowed[i]` lets in, and gets 0 while fewer than `minimum` are."""
    if vecs.shape[0] == 0:
        return np.zeros(0)
    x = _by_kind(vecs, title_only, means)
    got = top_k_masked(x, x, k, ~allowed)
    return np.where(allowed.sum(axis=1) >= minimum, got, 0.0)


def sighting_feeds(conn: sqlite3.Connection, ids: Sequence[int]) -> Dict[int, set]:
    out: Dict[int, set] = {i: set() for i in ids}
    for start in range(0, len(ids), 500):
        chunk = list(ids[start:start + 500])
        for cand_id, feed in conn.execute(f"SELECT cand_id, feed FROM sightings WHERE cand_id IN "
                                          f"({', '.join('?' * len(chunk))})", chunk):
            out[cand_id].add(feed)
    return out


def features(rows: List[sqlite3.Row], vecs: np.ndarray, lib: LibraryVectors, profiles: np.ndarray,
              pos: Tuple[np.ndarray, np.ndarray], neg: Tuple[np.ndarray, np.ndarray], feeds: Dict[int, set],
              means: Means = None, exclude: Optional[Sequence[AbstractSet[str]]] = None,
              profile_keys: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """The features of each row. `exclude` (the learned fit's rows): per row, the library item keys `a` and `p`
    leave out, besides any library vector at cosine 0.995 or more; `profile_keys` names the profile rows."""
    title_only = np.array([bool(r["title_only"]) for r in rows])
    if exclude is not None:
        a = _a_excluding(vecs, title_only, lib, means, exclude)
        p = _p_excluding(vecs, profiles, profile_keys, means, exclude)
    else:
        # Each kind against its own library vectors: a title-only candidate against title-only vectors.
        a = a_scores(vecs, title_only, lib, means)
        if means is None:
            p = top_k_to(vecs, profiles, TOP_A)
        else:
            # p uses the title and abstract mean on both sides, whatever the candidate's kind.
            p = top_k_to(center(vecs, means[0]), center(profiles, means[0]), TOP_A)
    x = _by_kind(vecs, title_only, means)
    s_pos = label_similarity(x, _by_kind(pos[0], pos[1], means))
    s_neg = label_similarity(x, _by_kind(neg[0], neg[1], means))
    out = []
    for i, r in enumerate(rows):
        seen = feeds.get(int(r["cand_id"]), set())
        flags = {f"feed_{f}": int(f in seen) for f in sorted(set(BUILT) | seen)}
        out.append({"a": round(float(a[i]), 6), "p": round(float(p[i]), 6), "s_pos": round(float(s_pos[i]), 6),
                    "s_neg": round(float(s_neg[i]), 6), "cites": round(math.log1p(r["library_cites"] or 0), 6),
                    **flags, "title_only": int(title_only[i])})
    return out
