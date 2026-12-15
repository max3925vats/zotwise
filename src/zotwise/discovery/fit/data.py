"""The learned fit's training set.

Every label with its weight. Before the features: labelled candidates with a DOI and no `enriched_at` are looked
up in OpenAlex (most positives were in the library when found and were never enriched, so their `cites` would
read 0), and labelled candidates not embedded yet are embedded. No feature may see its own label:

- `a` and `p` leave out the candidate's own library item (matched by DOI, else title key) and any library
  vector at cosine 0.995 or more (features.features with `exclude`).
- `s_pos` and `s_neg` leave out the candidate itself and its duplicates (cosine 0.995 or more), and inside
  cross-validation see only the labels of the other folds (`label_columns` with a fold pool).

Unlabelled candidates are scored as before, against every label (prefilter).
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ...config import Config
from ...net.http import JsonClient
from ...related import cache
from ...related.embeddings import EmbedderFactory
from ..bars import Bar
from ..enrich import EnrichStats, enrich_ids
from ..features import candidate_text, features, pooled_label_similarity, profile_vectors, sighting_feeds
from ..feeds import BUILT
from ..labels import POS_WEIGHT
from ..score import duplicates
from ..store import library_openalex_ids, normalize_doi, title_key
from ..vectors import cached_vectors, embed_texts, library_matrices, separator_for

logger = logging.getLogger(__name__)

# The fixed feature order: the model is stored and read by these names.
FEATURES: Tuple[str, ...] = ("a", "p", "s_pos", "s_neg", "cites", *(f"feed_{f}" for f in BUILT), "title_only")


@dataclass
class TrainingSet:
    """Row i of every array is labelled candidate `ids[i]`."""

    ids: np.ndarray                               # cand_id
    y: np.ndarray                                 # 1 positive, 0 negative
    w: np.ndarray                                 # label weight
    sources: List[str]
    title_only: np.ndarray                        # bool
    base: List[Dict[str, Any]]                    # features without the label columns
    vecs: np.ndarray                              # raw vectors, for the label columns
    dup: np.ndarray                               # rows by rows: itself or cosine 0.995 or more
    means: Any = None                             # the base bar's centering means (None when raw)
    n_unknown_cites: int = 0                      # labelled candidates whose `cites` is unknown
    not_embedded: int = 0                         # labelled candidates without text or vector (left out)
    enrich: Optional[EnrichStats] = None
    notes: List[str] = field(default_factory=list)

    @property
    def n(self) -> int:
        return int(self.ids.shape[0])

    def weights(self) -> Tuple[float, float]:
        """(positive weight, negative weight)."""
        return float(self.w[self.y == 1].sum()), float(self.w[self.y == 0].sum())


def label_counts(conn: sqlite3.Connection) -> Tuple[float, float, int, int]:
    """(positive weight, negative weight, positives, negatives) over every stored label."""
    rows = conn.execute("SELECT label, SUM(weight), COUNT(*) FROM labels GROUP BY label").fetchall()
    got = {r[0]: (float(r[1] or 0.0), int(r[2])) for r in rows}
    pos, neg = got.get("pos", (0.0, 0)), got.get("neg", (0.0, 0))
    return pos[0], neg[0], pos[1], neg[1]


def library_item_of(items: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """(DOI -> item key, title key -> item key) over the inventory items."""
    by_doi: Dict[str, str] = {}
    by_key: Dict[str, str] = {}
    for item in items:
        doi = normalize_doi(item.get("doi"))
        if doi:
            by_doi.setdefault(doi, item["item_key"])
        key = title_key(item.get("title"), (item.get("first_author") or {}).get("last"))
        if key:
            by_key.setdefault(key, item["item_key"])
    return by_doi, by_key


def _labelled(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute("SELECT c.*, l.label AS l_label, l.weight AS l_weight, l.source AS l_source FROM labels l "
                        "JOIN candidates c USING (cand_id) ORDER BY c.cand_id").fetchall()


def _enrich_labelled(client: JsonClient, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                     now: datetime) -> EnrichStats:
    rows = conn.execute("SELECT c.cand_id, c.doi FROM labels l JOIN candidates c USING (cand_id) "
                        "WHERE c.doi IS NOT NULL AND c.enriched_at IS NULL ORDER BY c.cand_id").fetchall()
    return enrich_ids(client, conn, {r[1]: int(r[0]) for r in rows}, library_openalex_ids(conn, items), now)


def build_training(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                   client: Optional[JsonClient], now: datetime, factory: Optional[EmbedderFactory],
                   base: Bar) -> TrainingSet:
    """The labelled candidates and their leakage-safe base features. `client` None skips enrichment."""
    stats = _enrich_labelled(client, conn, items, now) if client is not None else None
    separator = separator_for(cfg.embedding_model)
    rows = _labelled(conn)
    texts = {int(r["cand_id"]): t for r in rows for t in [candidate_text(r, separator)] if t}
    embed_texts(cfg, {f"cand:{i}": t for i, t in texts.items()}, factory)
    vectors = cached_vectors(cfg, list(texts.values()))
    have = [r for r in rows if int(r["cand_id"]) in texts and cache.profile_sha(texts[int(r["cand_id"])]) in vectors]
    by_doi, by_key = library_item_of(items)
    exclude: List[AbstractSet[str]] = []
    for r in have:
        own = by_doi.get(r["doi"] or "") or by_key.get(r["title_key"] or "")
        exclude.append(frozenset({own}) if own else frozenset())
    lib = library_matrices(cfg, items)
    profile_keys, profiles, _, _, note = profile_vectors(cfg)
    notes = [note] if note else []
    vecs = (np.vstack([vectors[cache.profile_sha(texts[int(r["cand_id"])])] for r in have]) if have
            else np.zeros((0, 0)))
    empty = (np.zeros((0, 0)), np.zeros(0, dtype=bool))
    feats = (features(have, vecs, lib, profiles, empty, empty, sighting_feeds(conn, [int(r["cand_id"]) for r in have]),
                      base.means, exclude=exclude, profile_keys=profile_keys) if have else [])
    dup = duplicates(vecs, vecs) if have else np.zeros((0, 0), dtype=bool)
    if have:
        np.fill_diagonal(dup, True)
    return TrainingSet(
        ids=np.array([int(r["cand_id"]) for r in have], dtype=np.int64),
        y=np.array([int(r["l_label"] == "pos") for r in have], dtype=np.int64),
        w=np.array([float(r["l_weight"] if r["l_weight"] is not None else POS_WEIGHT) for r in have]),
        sources=[str(r["l_source"]) for r in have], title_only=np.array([bool(r["title_only"]) for r in have]),
        base=feats, vecs=vecs, dup=dup, means=base.means,
        n_unknown_cites=sum(1 for r in have if r["library_cites"] is None),     # over the rows the fit uses
        not_embedded=len(rows) - len(have), enrich=stats, notes=notes)


def full_pool(ts: TrainingSet) -> np.ndarray:
    """Every other label, less duplicates: the final refit's label columns."""
    return ~ts.dup


def fold_pool(ts: TrainingSet, folds: np.ndarray, k: int) -> np.ndarray:
    """Fold k's fit: every row sees only the labels outside fold k, less itself and its duplicates. Rows in
    the training folds so see the other training labels, rows in fold k every training label."""
    return (folds[None, :] != k) & ~ts.dup


def label_columns(ts: TrainingSet, pool: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """(s_pos, s_neg) of every row under the pool."""
    pos = pool & (ts.y[None, :] == 1)
    neg = pool & (ts.y[None, :] == 0)
    return (pooled_label_similarity(ts.vecs, ts.title_only, pos, ts.means),
            pooled_label_similarity(ts.vecs, ts.title_only, neg, ts.means))


def matrix(ts: TrainingSet, s_pos: np.ndarray, s_neg: np.ndarray) -> np.ndarray:
    """The rows in FEATURES order; a feed flag a row lacks reads 0."""
    out = np.zeros((ts.n, len(FEATURES)))
    for i, f in enumerate(ts.base):
        row = {**f, "s_pos": float(s_pos[i]), "s_neg": float(s_neg[i])}
        out[i] = [float(row.get(name, 0.0)) for name in FEATURES]
    return out


def feature_matrix(feats: Sequence[Dict[str, Any]]) -> np.ndarray:
    """Stored feature dicts (scores.features) in FEATURES order, for prediction."""
    return np.array([[float(f.get(name, 0.0)) for name in FEATURES] for f in feats]).reshape(len(feats), len(FEATURES))
