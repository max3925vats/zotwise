"""`zotwise discovery tidy [-n]`: store upkeep, in four parts, in this order.

1. Retired scores: score rows under a model version nothing reads any more are deleted. Kept: the cold score in
   use, the learned score in use, the newest learned fit (its shadow numbers are read), and every version an
   unfinished explore, backlog or backfill run still reads. `bars` and `fits` rows stay, and so does the one row a
   seen record keeps (part 4). Before any row goes, a paper whose every row is under a retired version is scored
   again under the score in use from its cached vector, with the run's own feature code: no network, no
   enrichment, no model load. Without that it would be left with no score at all, and a paper with no score can
   never become a seen record. One with no cached vector keeps its old rows.
2. Match records: the rematch cache's copy of a match record is cleared where it equals the listing's own copy
   (alerts/cache.py CLEARABLE_RECORD); every reader of the cache then reads the listing's copy.
3. Raw alerts: the cached .eml of a message parsed at the current parser version and fetched more than
   `alerts_raw_keep_days` ago is deleted; its row stays with `raw_removed_at` set, so a fetch still skips it, and
   `alerts fetch --again` brings it back.
4. Seen records: a candidate first seen more than `discovery_slim_after_days` ago, below the bar under the score
   that judged it last, never in the library and never triaged, labelled, shown, ticked into Zotero or sent in a
   Batch API request still out, keeps its identifiers, title, dates, sightings and one score row (score and
   above_bar, features cleared) and loses its abstract, authors, venue, ISSNs, abstract source, its other score
   rows and its candidate vector in the embedding cache.

Papers are never deleted: a paper the store has seen stays known, so a feed that returns it does not bring it back
as new. The space a part frees stays inside the files as free pages until `discovery compact` gives it back.

Space freed, per part and file: the bytes of the values and rows the part removes, or, on a real run, the growth of
the file's free pages around it when that is larger; plus the bytes of the .eml files deleted. Free pages alone
undercount: clearing a column shrinks rows in place and leaves half-empty pages that only a VACUUM gives back (on
the real store, a tidy that cleared 210 MB of match records added 19 MB of free pages). With `-n`, nothing is
written and the store and cache are opened read-only, so the bytes are all it can give.

Under both locks (it writes the embedding cache, a library file), taken by the caller.
"""

import re
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, TextIO, Tuple

import numpy as np

from ..config import Config
from ..console import is_verbose, say
from ..related import cache as vector_cache
from ..related.embeddings import cache_revision
from .alerts.cache import CLEARABLE_RECORD
from .alerts.parse import ALERT_PARSER_VERSION, PARSED
from .alerts.rematch import pending_batch_ids
from .bars import active_model, current_bar, learned_in_use
from .cuts import CENTERED
from .features import candidate_text, profile_matrix
from .fit.weekly import learned_score_rows
from .prefilter import INSERT_SCORE, cold_score_rows, run_features
from .score import keys_hash
from .store import open_store_readonly, store_path
from .vectors import cached_vectors, library_matrices, openalex_abstracts, paper_texts, separator_for

MB = 1_000_000
COMPACT_ABOVE = 200 * MB     # free space inside the files above which the summary suggests `discovery compact`
CHUNK = 500                  # ids per IN (...) list, well under SQLite's variable limit
# A score row's bytes besides its features: the key, score, flag and time, and its entry in the primary key index.
SCORE_ROW_BYTES = 40
# Tables whose row for a paper means it was judged, shown or picked out by hand: such a paper is never slimmed.
JUDGED_TABLES = ("triage", "triage_superseded", "labels", "shown", "zotero_adds", "reading_ticks", "trial_samples",
                 "trial_verdicts", "backlog_members")
SLIM_COLUMNS = ("abstract", "authors", "venue", "issns", "abstract_source")


@dataclass
class Part:
    """One part's result: what it removed (one line), and the bytes freed in the store, the embedding cache and
    on disk (deleted files)."""

    name: str
    line: str = ""
    store: int = 0
    cache: int = 0
    disk: int = 0
    notes: List[str] = field(default_factory=list)


@dataclass
class TidyReport:
    dry_run: bool
    parts: List[Part] = field(default_factory=list)
    free_store: int = 0          # free bytes inside the store after the tidy (estimated with -n)
    free_cache: int = 0

    def counts(self) -> Dict[str, Any]:
        """For the run's `runs` row."""
        return {p.name: {"store_bytes": p.store, "cache_bytes": p.cache, "disk_bytes": p.disk} for p in self.parts}

    @property
    def free(self) -> int:
        return self.free_store + self.free_cache

    def lines(self) -> List[str]:
        how = ("dry run, nothing written; space estimated from the size of what each part would remove"
               if self.dry_run else "space from the size of what each part removed, or the free pages it left when more")
        out = [f"discovery tidy ({how})"]
        for p in self.parts:
            freed = [f"{megabytes(p.store)} in the store"] if p.store else []
            freed += [f"{megabytes(p.cache)} in the embedding cache"] if p.cache else []
            freed += [f"{megabytes(p.disk)} on disk"] if p.disk else []
            verb = "would free" if self.dry_run else "freed"
            out.append(f"{p.name}: {p.line}; {verb} {', '.join(freed) if freed else 'nothing'}")
            out += [f"  {n}" for n in p.notes]
        out.append(self.summary())
        return out

    def summary(self) -> str:
        head = (f"Free inside the files{' after a real tidy (estimated)' if self.dry_run else ''}: store "
                f"{megabytes(self.free_store)}, embedding cache {megabytes(self.free_cache)}")
        if self.free > COMPACT_ABOVE:
            return head + "; `zotwise discovery compact` gives it back to the disk"
        return head


def megabytes(n: int) -> str:
    return f"{n / MB:,.1f} MB"


def _free(conn: Optional[sqlite3.Connection]) -> int:
    """Bytes in the file's free pages: what a VACUUM would give back, short of half-empty pages."""
    if conn is None:
        return 0
    page = int(conn.execute("PRAGMA page_size").fetchone()[0])
    return page * int(conn.execute("PRAGMA freelist_count").fetchone()[0])


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _chunks(ids: Sequence[Any]) -> Iterable[List[Any]]:
    for start in range(0, len(ids), CHUNK):
        yield list(ids[start:start + CHUNK])


def _marks(n: int) -> str:
    return ", ".join("?" * n)


# ---- 1. retired scores ---------------------------------------------------------------------------------------


def _explore_versions(conn: sqlite3.Connection) -> Set[str]:
    """Versions an explore run still to finish reads: those under which one of its kept papers, not in the library,
    is above the bar and not triaged yet (what `explore triage` takes)."""
    if not _has(conn, "explore_papers"):
        return set()
    rows = conn.execute(
        "SELECT DISTINCT s.model_version FROM explore_papers p JOIN scores s ON s.cand_id = p.cand_id "
        "JOIN candidates c ON c.cand_id = p.cand_id WHERE p.dropped IS NULL AND s.above_bar = 1 AND c.in_library = 0 "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = p.cand_id)")
    return {str(r[0]) for r in rows}


def _window_versions(cfg: Config, conn: sqlite3.Connection) -> Set[str]:
    """Versions a backlog or backfill window not done yet reads: the one it was ranked under (its queue), and every
    version its batches recorded (its stop point and its notes read those)."""
    from .backlog.windows import DONE, ranked_version, windows      # imported late: backlog imports this package
    from .queue import cut_ids
    if not _has(conn, "backlog_windows"):
        return set()
    open_windows = [w for w in windows(conn) if w.status != DONE]
    if not open_windows:
        return set()
    skip = cut_ids(cfg, conn)
    out: Set[str] = set()
    for w in open_windows:
        ranked = ranked_version(conn, w, skip)
        if ranked:
            out.add(ranked)
        out |= {str(r[0]) for r in conn.execute("SELECT DISTINCT model_version FROM backlog_batches WHERE window_id = ? "
                                                "AND model_version IS NOT NULL", (w.window_id,))}
    return out


def kept_versions(cfg: Config, conn: sqlite3.Connection) -> Dict[str, str]:
    """version -> why it is kept. Empty when there is no cold bar yet, and then nothing is retired."""
    cold = current_bar(conn, CENTERED in cfg.discovery_cuts)
    if cold is None:
        return {}
    kept = {cold.model_version: "cold score in use"}
    learned = learned_in_use(conn, cfg)
    if learned is not None:
        kept.setdefault(learned.model_version, "learned score in use")
    newest = conn.execute("SELECT fit_id FROM fits ORDER BY fitted_at DESC, fit_id DESC LIMIT 1").fetchone() \
        if _has(conn, "fits") else None
    if newest is not None:
        kept.setdefault(str(newest[0]), "newest learned fit")
    for v in sorted(_explore_versions(conn)):
        kept.setdefault(v, "an explore run still to triage")
    for v in sorted(_window_versions(cfg, conn)):
        kept.setdefault(v, "a backlog or backfill window not done")
    return kept


# A seen record's one score row (part 4) is never retired with its version: it is the record of how it was judged.
_NOT_SEEN = "cand_id NOT IN (SELECT cand_id FROM candidates WHERE slimmed_at IS NOT NULL)"


def _orphans(conn: sqlite3.Connection, kept: Sequence[str]) -> List[sqlite3.Row]:
    """Papers outside the library, not seen records, with score rows and none under a kept version: once the
    retired rows go they would have no score at all."""
    return conn.execute(
        "SELECT * FROM candidates c WHERE c.in_library = 0 AND c.slimmed_at IS NULL "
        "AND EXISTS (SELECT 1 FROM scores s WHERE s.cand_id = c.cand_id) "
        f"AND NOT EXISTS (SELECT 1 FROM scores s WHERE s.cand_id = c.cand_id AND s.model_version IN ({_marks(len(kept))})) "
        "ORDER BY c.cand_id", list(kept)).fetchall()


_COLD_DIGEST = re.compile(r"^cold-\d{4}-\d{2}-\d{2}-([0-9a-f]+)")


@dataclass
class Rescore:
    scored: int = 0                  # papers scored again (rows written, or that would be with -n)
    above: int = 0                   # of them, above the bar under the score in use
    keep: Set[int] = field(default_factory=set)     # papers whose old rows stay
    why_kept: str = "no cached vector"
    notes: List[str] = field(default_factory=list)


def _rescore(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], kept: Sequence[str],
             now: datetime, dry: bool) -> Rescore:
    """Scores the orphans again under the cold score in use, and the learned one when one is in use, from their
    cached vectors. Reads the embedding cache only: a text not cached is never embedded here, its paper keeps its
    old rows."""
    out = Rescore()
    orphans = _orphans(conn, kept)
    if not orphans:
        return out
    cold = current_bar(conn, CENTERED in cfg.discovery_cuts)
    assert cold is not None        # kept is empty without one, and then nothing is retired
    lib = library_matrices(cfg, items)
    # The cold version names the library vectors its bar was computed on. Once they have changed (a run embedded
    # new library papers but has not computed the new bar yet), a score under it now would not be the score the
    # version stands for, so nothing is scored and every orphan keeps its rows until a run's new bar.
    found = _COLD_DIGEST.match(cold.model_version)
    if found is None or found.group(1) != keys_hash(lib.title_abstract_shas, lib.title_only_shas):
        out.keep = {int(r["cand_id"]) for r in orphans}
        out.why_kept = "the library vectors changed since the score in use was computed; a run scores them first"
        return out
    separator = separator_for(cfg.embedding_model)
    texts = {int(r["cand_id"]): t for r in orphans for t in [candidate_text(r, separator)] if t}
    vectors = cached_vectors(cfg, list(texts.values()))
    have = [r for r in orphans if int(r["cand_id"]) in texts
            and vector_cache.profile_sha(texts[int(r["cand_id"])]) in vectors]
    out.keep = {int(r["cand_id"]) for r in orphans} - {int(r["cand_id"]) for r in have}
    if not have:
        return out
    vecs = np.vstack([vectors[vector_cache.profile_sha(texts[int(r["cand_id"])])] for r in have])
    profiles, _, _, note = profile_matrix(cfg)
    if note:
        out.notes.append(note)
    stamp = now.isoformat()
    rows = cold_score_rows(have, run_features(cfg, conn, have, vecs, lib, profiles, cold.means), cold, stamp)
    learned = learned_in_use(conn, cfg)
    learned_rows: Optional[List[Any]] = None
    if learned is not None:
        feats = run_features(cfg, conn, have, vecs, lib, profiles, learned.means)
        ids = [int(r["cand_id"]) for r in have]
        # Every orphan is an old paper: the learned score lifts it above the bar only if the cold one does too.
        cold_above = {r[0] for r in rows if r[4]}
        learned_rows = [r if r[0] in cold_above else (*r[:4], 0, r[5])
                        for r in learned_score_rows(conn, learned, None, ids, feats, set(), None, stamp) or []]
        if not learned_rows:
            out.notes.append(f"learned score {learned.model_version} cannot score without its run's refit: "
                             "scored under the cold score only")
            learned_rows = None
    out.scored = len(rows)
    in_use = learned_rows if learned_rows is not None else rows
    out.above = sum(int(r[4]) for r in in_use)
    if not dry:
        conn.executemany(INSERT_SCORE, rows + (learned_rows or []))
        conn.commit()
    return out


def _retired(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime,
             dry: bool) -> Tuple[Part, Set[str]]:
    part = Part("Retired scores")
    kept = kept_versions(cfg, conn)
    if not kept:
        part.line = "no cold bar yet, so no score is retired"
        return part, set()
    every = [str(r[0]) for r in conn.execute("SELECT DISTINCT model_version FROM scores")]
    retired = sorted(v for v in every if v not in kept)
    part.notes.append("kept: " + ", ".join(f"{v} ({why})" for v, why in kept.items()))
    if not retired:
        part.line = "no retired version"
        return part, set()
    again = _rescore(cfg, conn, items, list(kept), now, dry)
    part.notes += again.notes
    # The rows of a paper kept are not retired with their version: they are all it has.
    keep = sorted(again.keep)
    marks = _marks(len(retired))
    # As one JSON list, not an IN list: thousands of ids would pass SQLite's variable limit.
    spare = "cand_id NOT IN (SELECT value FROM json_each(?))"
    keep_json = json.dumps(keep)
    rows, size = conn.execute(
        f"SELECT COUNT(*), SUM(COALESCE(LENGTH(CAST(features AS BLOB)), 0) + 2 * LENGTH(model_version) "
        f"+ {SCORE_ROW_BYTES}) FROM scores WHERE model_version IN ({marks}) AND {_NOT_SEEN} AND {spare}",
        (*retired, keep_json)).fetchone()
    would = "would " if dry else ""
    part.line = (f"{int(rows or 0):,} score rows under {len(retired)} retired versions; "
                 f"{would}re-score{'' if dry else 'd'} {again.scored:,}, {'keep' if dry else 'kept'} "
                 f"{len(keep):,} ({again.why_kept})")
    if again.scored:
        part.notes.append(f"of those scored again, {again.above:,} are above the bar under the score in use")
    if is_verbose():
        part.notes.append("retired: " + ", ".join(retired))
    if dry:
        part.store = int(size or 0)
        return part, set(retired)
    before = _free(conn)
    conn.execute(f"DELETE FROM scores WHERE model_version IN ({marks}) AND {_NOT_SEEN} AND {spare}",
                 (*retired, keep_json))
    conn.commit()
    part.store = max(int(size or 0), _free(conn) - before)
    return part, set(retired)


# ---- 2. match records ----------------------------------------------------------------------------------------


_CLEARABLE = (f"FROM alert_resolve r JOIN alert_listings l USING (msg_uid, idx) WHERE {CLEARABLE_RECORD}")


def _records(conn: sqlite3.Connection, dry: bool) -> Part:
    part = Part("Match records")
    if not _has(conn, "alert_resolve"):
        part.line = "no rematch cache"
        return part
    n, size = conn.execute(f"SELECT COUNT(*), SUM(LENGTH(CAST(r.record AS BLOB))) {_CLEARABLE}").fetchone()
    part.line = f"{int(n or 0):,} rematch cache copies equal to their listing's record cleared"
    if dry or not n:
        part.store = int(size or 0) if dry else 0
        return part
    before = _free(conn)
    conn.execute(f"UPDATE alert_resolve SET record = NULL WHERE rowid IN (SELECT r.rowid {_CLEARABLE})")
    conn.commit()
    part.store = max(int(size or 0), _free(conn) - before)
    return part


# ---- 3. raw alerts -------------------------------------------------------------------------------------------


def _raw(cfg: Config, conn: sqlite3.Connection, now: datetime, dry: bool) -> Part:
    part = Part("Raw alerts")
    days = cfg.alerts_raw_keep_days
    if days <= 0:
        part.line = "alerts_raw_keep_days is 0: every cached file is kept"
        return part
    cutoff = (now - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT msg_uid, path FROM alert_messages WHERE status = ? AND parser_version = ? AND raw_removed_at IS NULL "
        "AND path IS NOT NULL AND julianday(fetched_at) < julianday(?) ORDER BY msg_uid",
        (PARSED, ALERT_PARSER_VERSION, cutoff)).fetchall()
    gone = 0
    stamp = now.isoformat()
    for chunk in _chunks(rows):
        for r in chunk:
            path = cfg.data_dir / r["path"]
            try:
                part.disk += path.stat().st_size
            except OSError:
                gone += 1
            if not dry:
                path.unlink(missing_ok=True)
        if not dry:
            # Marked chunk by chunk, so a tidy cut short leaves no deleted file unmarked for long.
            conn.execute(f"UPDATE alert_messages SET raw_removed_at = ? WHERE msg_uid IN ({_marks(len(chunk))})",
                         (stamp, *[r["msg_uid"] for r in chunk]))
            conn.commit()
    part.line = (f"{len(rows):,} cached files of messages parsed at parser version {ALERT_PARSER_VERSION} and fetched "
                 f"over {days} days ago deleted" + (f" ({gone} already gone)" if gone else ""))
    return part


# ---- 4. seen records -----------------------------------------------------------------------------------------


@dataclass
class Seen:
    cand_id: int
    judged_by: str        # the version of the score row it keeps
    text: Optional[str]   # the text its vector was embedded from, read before it is dropped


def _eligible(cfg: Config, conn: sqlite3.Connection, now: datetime, retired: Set[str]) -> List[Seen]:
    """The candidates that become seen records now. The score that judged a paper last is its row under the score
    in use when it has one, else its newest row; `retired` versions are left out, as part 1 deletes them (a dry
    run has not)."""
    bar = active_model(conn, cfg)
    in_use = bar.model_version if bar is not None else ""
    cutoff = (now - timedelta(days=cfg.discovery_slim_after_days)).isoformat()
    judged = " ".join(f"AND NOT EXISTS (SELECT 1 FROM {t} x WHERE x.cand_id = c.cand_id)"
                      for t in JUDGED_TABLES if _has(conn, t))
    skip = sorted(retired)
    rows = conn.execute(
        "WITH last AS (SELECT cand_id, model_version, above_bar, ROW_NUMBER() OVER (PARTITION BY cand_id ORDER BY "
        "model_version = ? DESC, scored_at DESC, model_version DESC) AS n FROM scores "
        f"WHERE model_version NOT IN ({_marks(len(skip))})) "
        "SELECT c.cand_id, c.title, c.abstract, c.title_only, last.model_version AS judged_by FROM candidates c "
        "JOIN last ON last.cand_id = c.cand_id AND last.n = 1 WHERE last.above_bar = 0 AND c.slimmed_at IS NULL "
        "AND c.in_library = 0 AND COALESCE(c.library_has_preprint, 0) = 0 AND julianday(c.first_seen) < julianday(?) "
        f"{judged} ORDER BY c.cand_id", (in_use, *skip, cutoff)).fetchall()
    pending = pending_batch_ids(conn)
    separator = separator_for(cfg.embedding_model)
    return [Seen(int(r["cand_id"]), str(r["judged_by"]), candidate_text(r, separator))
            for r in rows if int(r["cand_id"]) not in pending]


def _shared_texts(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], seen: Set[int]) -> Set[str]:
    """The cache keys (text sha256) other papers still need: candidates that stay full records and library papers.
    A seen record's vector is kept when one of them has the same text."""
    separator = separator_for(cfg.embedding_model)
    out: Set[str] = set()
    for r in conn.execute("SELECT cand_id, title, abstract, title_only FROM candidates WHERE slimmed_at IS NULL"):
        if int(r["cand_id"]) in seen:
            continue
        text = candidate_text(r, separator)
        if text:
            out.add(vector_cache.profile_sha(text))
    for t in paper_texts(items, openalex_abstracts(cfg.data_dir, items), separator):
        out.add(vector_cache.profile_sha(t.title_only))
        if t.title_abstract:
            out.add(vector_cache.profile_sha(t.title_abstract))
    return out


def _seen_store_bytes(conn: sqlite3.Connection, seen: Sequence[Seen]) -> int:
    """The dropped columns, the cleared features and the other score rows, for an estimate."""
    total = 0
    for chunk in _chunks([s.cand_id for s in seen]):
        cols = " + ".join(f"COALESCE(LENGTH(CAST({c} AS BLOB)), 0)" for c in SLIM_COLUMNS)
        total += int(conn.execute(f"SELECT SUM({cols}) FROM candidates WHERE cand_id IN ({_marks(len(chunk))})",
                                  chunk).fetchone()[0] or 0)
    keep = {s.cand_id: s.judged_by for s in seen}
    for chunk in _chunks(list(keep)):
        for r in conn.execute(f"SELECT cand_id, model_version, COALESCE(LENGTH(CAST(features AS BLOB)), 0) AS f FROM "
                              f"scores WHERE cand_id IN ({_marks(len(chunk))})", chunk):
            mine = keep[int(r["cand_id"])] == r["model_version"]
            total += int(r["f"]) + (0 if mine else 2 * len(str(r["model_version"])) + SCORE_ROW_BYTES)
    return total


def _seen(cfg: Config, conn: sqlite3.Connection, vectors: Optional[sqlite3.Connection],
          items: Sequence[Dict[str, Any]], now: datetime, retired: Set[str], dry: bool) -> Part:
    part = Part("Seen records")
    days = cfg.discovery_slim_after_days
    if days <= 0:
        part.line = "discovery_slim_after_days is 0: no paper becomes a seen record"
        return part
    seen = _eligible(cfg, conn, now, retired)
    ids = [s.cand_id for s in seen]
    other = 0
    for chunk in _chunks(ids):
        other += int(conn.execute(f"SELECT COUNT(*) FROM scores WHERE cand_id IN ({_marks(len(chunk))})",
                                  chunk).fetchone()[0])
    other -= len(seen)
    # The vectors to drop: keyed by the text exactly as scoring embedded it, under the configured model.
    shas: List[str] = []
    model, revision = cfg.embedding_model, cfg.embedding_revision
    if seen and model and revision and vectors is not None:
        shared = _shared_texts(cfg, conn, items, set(ids))
        shas = sorted({vector_cache.profile_sha(s.text) for s in seen if s.text} - shared)
        rev = cache_revision(model, revision)
        have = vector_cache.stored_bytes(vectors, model, rev, shas)
        shas = [s for s in shas if s in have]
    elif seen and not (model and revision):
        part.notes.append("embedding_model or embedding_revision not set: no vector deleted")
    part.line = (f"{len(seen):,} papers first seen over {days} days ago, below the bar and never judged became seen "
                 f"records; {max(other, 0):,} other score rows and {len(shas):,} vectors dropped")
    if dry:
        part.store = _seen_store_bytes(conn, seen)
        if shas and model and revision:
            part.cache = sum(vector_cache.stored_bytes(vectors, model, cache_revision(model, revision), shas).values())
        return part
    if not seen:
        return part
    removed = _seen_store_bytes(conn, seen)
    removed_cache = sum(vector_cache.stored_bytes(vectors, model, cache_revision(model, revision), shas).values()) \
        if shas and vectors is not None and model and revision else 0
    before = _free(conn)
    stamp = now.isoformat()
    nulls = ", ".join(f"{c} = NULL" for c in SLIM_COLUMNS)
    for chunk in _chunks(ids):
        conn.execute(f"UPDATE candidates SET {nulls}, slimmed_at = ? WHERE cand_id IN ({_marks(len(chunk))})",
                     (stamp, *chunk))
    conn.executemany("DELETE FROM scores WHERE cand_id = ? AND model_version != ?",
                     [(s.cand_id, s.judged_by) for s in seen])
    conn.executemany("UPDATE scores SET features = NULL WHERE cand_id = ? AND model_version = ?",
                     [(s.cand_id, s.judged_by) for s in seen])
    conn.commit()
    part.store = max(removed, _free(conn) - before)
    if shas and vectors is not None and model and revision:
        before = _free(vectors)
        vector_cache.delete(vectors, model, cache_revision(model, revision), shas)
        vectors.commit()
        part.cache = max(removed_cache, _free(vectors) - before)
    return part


# ---- the whole tidy ------------------------------------------------------------------------------------------


def tidy(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime,
         dry_run: bool = False, vectors_path: Optional[Path] = None) -> TidyReport:
    """The four parts on an open store (read-only with `dry_run`), in order. The embedding cache is opened here:
    read-only with `dry_run`, never created when there is none."""
    path = vectors_path or cfg.embeddings_path
    vectors = None
    if path.exists():
        vectors = vector_cache.open_readonly(path) if dry_run else sqlite3.connect(path, timeout=60.0)
    try:
        report = TidyReport(dry_run)
        start_store, start_cache = _free(conn), _free(vectors)
        part, retired = _retired(cfg, conn, items, now, dry_run)
        report.parts.append(part)
        report.parts.append(_records(conn, dry_run))
        report.parts.append(_raw(cfg, conn, now, dry_run))
        report.parts.append(_seen(cfg, conn, vectors, items, now, retired, dry_run))
        # What a compact would give back: the free pages there were, plus what each part freed (rows shrunk in place
        # included, which free pages miss), or the free pages now when they say more.
        report.free_store = max(_free(conn), start_store + sum(p.store for p in report.parts))
        report.free_cache = max(_free(vectors), start_cache + sum(p.cache for p in report.parts))
        if not dry_run:
            # The deletes went to the write-ahead log; folded back now, while the locks are held, so the log does not
            # stay as large as what was removed.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return report
    finally:
        if vectors is not None:
            vectors.close()


def tidy_command(cfg: Config, items: Sequence[Dict[str, Any]], dry_run: bool, now: datetime,
                 out: Optional[TextIO]) -> int:
    """`discovery tidy [-n]`, the locks held by the caller. With -n the store and the cache are opened read-only."""
    from .store import open_store
    path = store_path(cfg.data_dir)
    if not path.exists():
        say("discovery tidy: no discovery store yet; nothing to tidy", out)
        return 0
    conn = open_store_readonly(path) if dry_run else open_store(path)
    assert conn is not None
    try:
        report = tidy(cfg, conn, items, now, dry_run)
    finally:
        conn.close()
    for line in report.lines():
        say(line, out)
    return 0
