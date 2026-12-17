"""`discovery score` and the scoring step of a run.

Order: mark candidates in the library; embed the missing library vectors; take the cold bar for the current
library vectors (bars.py); enrich unscored candidates from OpenAlex; embed the candidates; compute the features
(features.py); store one `scores` row per candidate under the model version. A candidate already scored under
the current version is skipped, so a run scores only what is new, and a changed library (a new vector) is a
new version under which everything is scored again.

Score is `a`; `above_bar` is the score at or above the bar for the candidate's kind (title only or not).

Staged cuts: candidates a cut that is on removes (cuts.py) are not enriched or scored. Seen records (store.py) are
never enriched, scored or counted in the centering means; one a new weekly Scholar Alert sighted is brought back as
a full record first (enrich.restore_seen) and then scored like any other. With
`centered` on, the bar is the centered one and every feature uses centered vectors.
"""

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..config import Config
from ..console import stage
from ..net.http import JsonClient
from ..related import cache
from ..related.embeddings import EmbedderFactory
from .bars import Bar, candidate_vectors, ensure_bar
from .cuts import alerts_feed_on, CENTERED, Removal, excluded
from .enrich import EnrichStats, enrich, restore_seen
from .features import candidate_text, features, label_matrix, profile_matrix, sighting_feeds
from .feeds.scholar_alert import seen_to_bring_back
from .store import NOT_SLIMMED, library_openalex_ids, mark_in_library, not_weekly
from .vectors import LibraryVectors, cached_vectors, embed_library, embed_texts, library_matrices, separator_for

logger = logging.getLogger(__name__)


@dataclass
class ScoreStats:
    bar: Optional[Bar] = None
    bar_computed: bool = False
    enrich: Optional[EnrichStats] = None
    scored: int = 0
    scored_title_abstract: int = 0
    above_title_abstract: int = 0
    scored_title_only: int = 0
    above_title_only: int = 0
    no_vector: int = 0                     # candidates whose text could not be embedded
    profiles: int = 0
    profiles_missing: int = 0
    seen_back: Optional[EnrichStats] = None    # seen records a new weekly alert brought back (None: none due)
    notes: List[str] = field(default_factory=list)
    cuts_on: Tuple[str, ...] = ()
    removal: Removal = field(default_factory=Removal)
    excluded: AbstractSet[int] = frozenset()   # candidates the cuts that are on remove


def _all_ids(conn: sqlite3.Connection) -> List[int]:
    return [int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates")]


def unscored(conn: sqlite3.Connection, model_version: str) -> List[sqlite3.Row]:
    """Candidates outside the library with no score under the version; never a seen record, so a new cold bar or
    learned version does not score again what the store already judged and slimmed."""
    return conn.execute(f"SELECT * FROM candidates c WHERE in_library = 0 AND {NOT_SLIMMED} AND NOT EXISTS "
                        "(SELECT 1 FROM scores s WHERE s.cand_id = c.cand_id AND s.model_version = ?) "
                        "ORDER BY cand_id", (model_version,)).fetchall()


INSERT_SCORE = ("INSERT OR REPLACE INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                "VALUES (?,?,?,?,?,?)")


def run_features(cfg: Config, conn: sqlite3.Connection, rows: Sequence[sqlite3.Row], vecs: np.ndarray,
                 lib: LibraryVectors, profiles: np.ndarray, means: Any) -> List[Dict[str, Any]]:
    """The features unlabelled scoring computes for these rows (row i has vector i): the labels as they stand,
    the rows' sightings, and the bar's centering means. The tidy's re-score uses it too, so a paper scored
    there gets exactly what a run would give it."""
    separator = separator_for(cfg.embedding_model)
    return features(list(rows), vecs, lib, profiles, label_matrix(conn, cfg, "pos", separator),
                    label_matrix(conn, cfg, "neg", separator),
                    sighting_feeds(conn, [int(r["cand_id"]) for r in rows]), means)


def cold_score_rows(rows: Sequence[sqlite3.Row], feats: Sequence[Dict[str, Any]], bar: Bar,
                    stamp: str) -> List[Tuple[int, str, str, float, int, str]]:
    """`scores` rows (for INSERT_SCORE) under a cold bar: score `a`, above when at or above its kind's bar."""
    out = []
    for r, f in zip(rows, feats):
        cut = bar.for_kind(bool(f["title_only"]))
        above = int(cut is not None and f["a"] >= cut)
        out.append((int(r["cand_id"]), bar.model_version, json.dumps(f, sort_keys=True), f["a"], above, stamp))
    return out


def score_candidates(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                     client: Optional[JsonClient], now: datetime,
                     factory: Optional[EmbedderFactory] = None,
                     only: Optional[AbstractSet[int]] = None) -> ScoreStats:
    """Score every candidate not in the library and not scored under the current version. `client` None
    skips enrichment (`--no-enrich`).

    The weekly path (`only` None) leaves backlog-only and unsighted candidates alone: not enriched, not scored,
    not in the bar's centering means. `discovery backlog rank` passes `only`, the backlog-only
    candidates, and scores just those, under the same bar.

    Raises:
        ValueError: no embedding model configured, a separator mismatch, or no library vectors at all.
    """
    on = tuple(cfg.discovery_cuts)
    stats = ScoreStats(cuts_on=on)
    mark_in_library(conn, items)
    back = seen_to_bring_back(conn) if client is not None and only is None else []
    if back and client is not None:
        # Before anything else reads the store: once back, the paper is a full record that the bar, enrichment
        # and scoring below take like any other. Without a client (--no-enrich) it stays a seen record until a
        # run that can ask OpenAlex.
        with stage(f"seen records back ({len(back)})"):
            stats.seen_back = restore_seen(client, conn, back, library_openalex_ids(conn, items), now)
    with stage("library vectors"):
        embed_library(cfg, items, factory)
        lib = library_matrices(cfg, items)
    if not lib.title_abstract_keys and not lib.title_only_keys:
        raise ValueError("no library vectors to score against; run `zotwise discovery vectors`")
    removal = excluded(conn, cfg.data_dir, set(on), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    weekly_skip = not_weekly(conn)
    # Everything outside `only` (backlog rank), or everything the weekly run leaves alone.
    outside = (frozenset(c for c in _all_ids(conn) if c not in only) if only is not None else weekly_skip)
    skip = removal.union(on) | outside
    # The centering means never take in backlog candidates, so the bar is the same whoever computes it.
    with stage("bar"):
        stats.bar, stats.bar_computed = ensure_bar(
            conn, lib, now, CENTERED in on, lambda: candidate_vectors(cfg, conn, removal.union(on) | weekly_skip))
    version = stats.bar.model_version
    if client is not None:
        with stage("enrichment (OpenAlex)"):
            stats.enrich = enrich(client, conn, version, library_openalex_ids(conn, items), now, skip,
                                  live=only is None)
        # Enrichment may have learnt primary topics the main topic cut judges by.
        removal = excluded(conn, cfg.data_dir, set(on), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
        skip = removal.union(on) | outside
    stats.removal, stats.excluded = removal, frozenset(skip)
    stats.notes.extend(removal.notes)
    separator = separator_for(cfg.embedding_model)
    rows = [r for r in unscored(conn, version) if int(r["cand_id"]) not in skip]
    # Only candidates with text are embedded or scored, so the empty ones are left out of texts.
    texts: Dict[int, str] = {}
    for r in rows:
        text = candidate_text(r, separator)
        if text:
            texts[int(r["cand_id"])] = text
    with stage(f"candidate vectors ({len(texts)})"):
        embed_texts(cfg, {f"cand:{i}": t for i, t in texts.items()}, factory)
        vectors = cached_vectors(cfg, list(texts.values()))
    have = [r for r in rows if int(r["cand_id"]) in texts and cache.profile_sha(texts[int(r["cand_id"])]) in vectors]
    stats.no_vector = len(rows) - len(have)
    profiles, stats.profiles, stats.profiles_missing, note = profile_matrix(cfg)
    if note:
        stats.notes.append(note)
    if not have:
        return stats
    with stage(f"scores ({len(have)})"):
        vecs = np.vstack([vectors[cache.profile_sha(texts[int(r["cand_id"])])] for r in have])
        feats = run_features(cfg, conn, have, vecs, lib, profiles, stats.bar.means)
    out = cold_score_rows(have, feats, stats.bar, now.isoformat())
    for f, row in zip(feats, out):
        above = row[4]
        if f["title_only"]:
            stats.scored_title_only += 1
            stats.above_title_only += above
        else:
            stats.scored_title_abstract += 1
            stats.above_title_abstract += above
    conn.executemany(INSERT_SCORE, out)
    conn.commit()
    stats.scored = len(out)
    return stats


def summary_lines(stats: ScoreStats) -> List[str]:
    """The counts `discovery score` and a dry run print."""
    lines = [_cuts_line(stats)]
    bar = stats.bar
    if bar is not None:
        lines.append(f"Model {bar.model_version} ({'computed now' if stats.bar_computed else 'stored'}): bar "
                     f"{_num(bar.title_abstract)} title and abstract ({bar.n_title_abstract} library vectors), "
                     f"{_num(bar.title_only)} title only ({bar.n_title_only})")
    e = stats.enrich
    if e is not None:
        lines.append(f"Enriched {e.enriched} of {e.due} (abstracts gained {e.abstracts_gained}, unknown to OpenAlex "
                     f"{e.unknown}, still due {e.failed}; {e.requests} requests)")
        if e.stopped:
            lines.append(f"  enrichment stopped: {e.stopped}; the rest scored with what they have")
    else:
        lines.append("Enrichment skipped (--no-enrich)")
    back = stats.seen_back
    if back is not None:
        lines.append(f"Seen records back from a weekly alert: {back.enriched} with their full record from OpenAlex, "
                     f"{back.unknown} with what they kept (OpenAlex had nothing), {back.failed} still waiting")
    lines.append(f"Scored {stats.scored}; above the bar: title and abstract {stats.above_title_abstract} of "
                 f"{stats.scored_title_abstract}, title only {stats.above_title_only} of {stats.scored_title_only}")
    if stats.no_vector:
        lines.append(f"  {stats.no_vector} candidates without a title or vector were not scored")
    lines.append(f"Extraction profiles missing from the cache: {stats.profiles_missing} of {stats.profiles} "
                 "(skipped in p)")
    lines.extend(stats.notes)
    return lines


def _cuts_line(stats: ScoreStats) -> str:
    """The cuts that are on and how many stored candidates each removes (not scored)."""
    if not stats.cuts_on:
        return "Cuts on: none"
    parts = [f"{n} (removes {len(stats.removal.removed[n])})" if n in stats.removal.removed else n
             for n in stats.cuts_on]
    return "Cuts on: " + ", ".join(parts)


def _num(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.4f}"


def above_counts(conn: sqlite3.Connection, model_version: str, ids: Sequence[int]) -> int:
    """How many of the candidates are above the bar under the version."""
    total = 0
    for start in range(0, len(ids), 500):
        chunk = list(ids[start:start + 500])
        total += int(conn.execute(f"SELECT COUNT(*) FROM scores WHERE model_version = ? AND above_bar = 1 AND cand_id "
                                  f"IN ({', '.join('?' * len(chunk))})", [model_version, *chunk]).fetchone()[0])
    return total
