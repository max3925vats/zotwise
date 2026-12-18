"""Last week's candidates for the learned fit's report and switch rule: the candidates
first sighted by the last good run of kind `run` (ok or partial), not in the library and not removed by a cut that is on, with
fresh features under the current labels (as unlabelled scoring computes them, with the base bar's means).
"""

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ...config import Config
from ...related import cache
from ...related.embeddings import EmbedderFactory
from ..collect import week_start
from ..bars import Bar
from ..cuts import alerts_feed_on, excluded
from ..features import candidate_text, features, label_matrix, profile_matrix, sighting_feeds
from ..outcome import GOOD_RUN
from ..store import NOT_SLIMMED
from ..vectors import cached_vectors, embed_texts, library_matrices, separator_for
from .data import feature_matrix


@dataclass
class Week:
    run_id: Optional[str] = None
    ids: List[int] = field(default_factory=list)
    X: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    cold_above: int = 0           # at or above the cold bar of its kind

    @property
    def n(self) -> int:
        return len(self.ids)

    def share(self, count: int) -> Optional[float]:
        return None if not self.ids else count / len(self.ids)


def last_run(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    # A partial run (some feeds failed) is this week's run as an ok one is.
    return conn.execute(f"SELECT run_id, start FROM runs WHERE kind = 'run' AND {GOOD_RUN} "
                        "ORDER BY start DESC LIMIT 1").fetchone()


def week_ids(conn: sqlite3.Connection, run: sqlite3.Row) -> List[int]:
    """Candidates with a sighting from the run and first seen no earlier than its week's start (its own start, or
    the first night that collected for it), not in the library."""
    start = week_start(conn, str(run["run_id"]), str(run["start"]))
    rows = conn.execute("SELECT DISTINCT c.cand_id FROM candidates c JOIN sightings g USING (cand_id) "
                        f"WHERE g.run_id = ? AND c.first_seen >= ? AND c.in_library = 0 AND {NOT_SLIMMED} ORDER BY c.cand_id",
                        (run["run_id"], start)).fetchall()
    return [int(r[0]) for r in rows]


def last_week(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], base: Bar,
              factory: Optional[EmbedderFactory]) -> Week:
    """Last week's candidates and their features (FEATURES order), and how many pass the cold bar."""
    run = last_run(conn)
    if run is None:
        return Week()
    on = set(cfg.discovery_cuts)
    removal = excluded(conn, cfg.data_dir, on, frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    gone = removal.union(on)
    wanted = [i for i in week_ids(conn, run) if i not in gone]
    if not wanted:
        return Week(str(run["run_id"]))
    marks = ", ".join("?" * len(wanted))
    rows = conn.execute(f"SELECT * FROM candidates WHERE cand_id IN ({marks}) ORDER BY cand_id", wanted).fetchall()
    have, feats = fresh_features(cfg, conn, items, rows, base, factory)
    if not have:
        return Week(str(run["run_id"]))
    cold = 0
    for f in feats:
        bar = base.for_kind(bool(f["title_only"]))
        cold += int(bar is not None and f["a"] >= bar)
    return Week(str(run["run_id"]), [int(r["cand_id"]) for r in have], feature_matrix(feats), cold)


def fresh_features(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], rows: Sequence[sqlite3.Row],
                   bar: Bar, factory: Optional[EmbedderFactory]) -> Tuple[List[sqlite3.Row], List[Dict[str, Any]]]:
    """(the rows with a text and a vector, their features under every label and the bar's means), as unlabelled
    scoring computes them; embeds any not cached."""
    separator = separator_for(cfg.embedding_model)
    texts = {int(r["cand_id"]): t for r in rows for t in [candidate_text(r, separator)] if t}
    embed_texts(cfg, {f"cand:{i}": t for i, t in texts.items()}, factory)
    vectors = cached_vectors(cfg, list(texts.values()))
    have = [r for r in rows if int(r["cand_id"]) in texts and cache.profile_sha(texts[int(r["cand_id"])]) in vectors]
    if not have:
        return [], []
    vecs = np.vstack([vectors[cache.profile_sha(texts[int(r["cand_id"])])] for r in have])
    profiles, _, _, _ = profile_matrix(cfg)
    feats = features(have, vecs, library_matrices(cfg, items), profiles, label_matrix(conn, cfg, "pos", separator),
                     label_matrix(conn, cfg, "neg", separator), sighting_feeds(conn, [int(r["cand_id"]) for r in have]),
                     bar.means)
    return have, feats
