"""Papers held for explore: what the weekly run's old two-year look-back pulled in.

The weekly run once asked each new seed's `citation` request two years back, and `s2_similar` the same. Those
papers swamp weekly triage, so they wait for the explore command instead.

A look-back sighting is a `citation` or `s2_similar` sighting from a weekly run (kind `run` or `dry_run`) of a paper
published before that run's window start: its `pub_date`, or 1 January of its `year` when that is all there is; a
paper with no date counts as look-back. A look-back paper is one with at least one weekly sighting, every one of
them a look-back sighting (a sighting of a run whose row is missing, or of a run with no window recorded, is never
look-back). The store's migration fills `held_for_explore` once with the look-back papers not yet triaged and not
in the library; nothing is deleted. A held paper is never due for weekly triage and never shown in a weekly note.
It is released by a later real run's sighting that is not look-back (the journal feed reporting it in its window,
say).
"""

import json
import sqlite3
from datetime import date
from typing import Optional, Set

SEED_FEEDS = ("citation", "s2_similar")
REASON = "lookback"
_FEEDS = "('citation', 's2_similar')"
# A candidate's publication day as YYYY-MM-DD (a partial date filled with the first day); NULL with no date.
PUB_DAY = ("(CASE WHEN length(c.pub_date) >= 10 THEN substr(c.pub_date, 1, 10) "
           "WHEN length(c.pub_date) = 7 THEN c.pub_date || '-01' "
           "WHEN length(c.pub_date) = 4 THEN c.pub_date || '-01-01' "
           "WHEN c.year IS NOT NULL THEN printf('%04d-01-01', c.year) END)")
_WINDOW_START = "json_extract(r.counts, '$.window[0]')"
# Sighting `g` of run `r` is a weekly one (any run but a backlog, backfill or explore run, a missing run row
# included).
_WEEKLY = "COALESCE(r.kind, '') NOT IN ('backlog', 'backfill', 'explore')"
# ... and a look-back one. Every term is true or false, never NULL, so NOT(...) is safe.
_LOOKBACK = (f"(g.feed IN {_FEEDS} AND COALESCE(r.kind, '') IN ('run', 'dry_run') AND {_WINDOW_START} IS NOT NULL "
             f"AND ({PUB_DAY} IS NULL OR {PUB_DAY} < {_WINDOW_START}))")
LOOKBACK_PAPERS = f"""
SELECT c.cand_id FROM candidates c
WHERE EXISTS (SELECT 1 FROM sightings g LEFT JOIN runs r ON r.run_id = g.run_id
              WHERE g.cand_id = c.cand_id AND {_WEEKLY})
  AND NOT EXISTS (SELECT 1 FROM sightings g LEFT JOIN runs r ON r.run_id = g.run_id
                  WHERE g.cand_id = c.cand_id AND {_WEEKLY} AND NOT {_LOOKBACK})
"""


def lookback_papers(conn: sqlite3.Connection) -> Set[int]:
    """Every look-back paper in the store, triaged or not."""
    return {int(r[0]) for r in conn.execute(LOOKBACK_PAPERS)}


def hold_lookback(conn: sqlite3.Connection, now: str) -> int:
    """Holds the look-back papers not yet triaged and not in the library; returns how many are held now."""
    conn.execute(f"INSERT OR IGNORE INTO held_for_explore (cand_id, reason, held_at) "
                 f"SELECT cand_id, ?, ? FROM ({LOOKBACK_PAPERS}) l WHERE NOT EXISTS "
                 f"(SELECT 1 FROM triage t WHERE t.cand_id = l.cand_id) AND NOT EXISTS "
                 f"(SELECT 1 FROM candidates x WHERE x.cand_id = l.cand_id AND x.in_library = 1)", (REASON, now))
    return held_count(conn)


def release_held(conn: sqlite3.Connection, run_id: str, window_start: date) -> int:
    """After a real run: releases every held paper this run sighted other than by look-back (any feed but
    citation and s2_similar, or one of those with a publication day on or after the window start). Returns how
    many were released."""
    cur = conn.execute(
        f"DELETE FROM held_for_explore WHERE cand_id IN (SELECT g.cand_id FROM sightings g JOIN candidates c "
        f"USING (cand_id) WHERE g.run_id = ? AND (g.feed NOT IN {_FEEDS} OR {PUB_DAY} >= ?))",
        (run_id, window_start.isoformat()))
    conn.commit()
    return int(cur.rowcount or 0)


def held_ids(conn: sqlite3.Connection) -> Set[int]:
    try:
        return {int(r[0]) for r in conn.execute("SELECT cand_id FROM held_for_explore")}
    except sqlite3.OperationalError:
        return set()      # a store from before the table, opened read-only


# Held rows that still mean a paper waiting: its candidate exists (a merge may have taken it into another) and is
# not in the library (a library paper is never triaged, held or not).
_HELD = ("held_for_explore h JOIN candidates c ON c.cand_id = h.cand_id AND COALESCE(c.in_library, 0) != 1")


def held_count(conn: sqlite3.Connection) -> int:
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {_HELD}").fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def held_above_bar(conn: sqlite3.Connection, version: str) -> int:
    """Held papers above the bar of `version`: the bar in use, as triage uses it."""
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {_HELD} JOIN scores s ON s.cand_id = h.cand_id "
                                "WHERE s.model_version = ? AND s.above_bar = 1", (version,)).fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def store_bar_version(conn: sqlite3.Connection) -> Optional[str]:
    """The bar in use, read from the store alone, for the migration, which opens the store without a config.

    It follows the bar in use as status finds it: the learned bar of the newest fit made active, else the newest
    cold bar, centered when the latest run that recorded its cuts had the `centered` cut on. The configured learned
    model and cuts are not at hand here, so the store's own record of them stands in. None before any bar."""
    from .bars import CENTERED_SUFFIX   # bars imports the vector stack, which the store's open should not need
    from .cuts import CENTERED
    try:
        row = conn.execute("SELECT b.model_version FROM fits f JOIN bars b ON b.model_version = f.fit_id "
                           "WHERE f.active_from IS NOT NULL AND b.kind = 'learned' "
                           "ORDER BY f.active_from DESC, f.fitted_at DESC LIMIT 1").fetchone()
        if row is not None:
            return str(row[0])
        cuts = conn.execute("SELECT json_extract(counts, '$.cuts') FROM runs WHERE "
                            "json_extract(counts, '$.cuts') IS NOT NULL ORDER BY start DESC LIMIT 1").fetchone()
        cold = [str(r[0]) for r in conn.execute("SELECT model_version FROM bars WHERE kind = 'cold' "
                                                "ORDER BY computed_at DESC")]
    except sqlite3.OperationalError:
        return None         # a store from before the fits, runs or bars tables
    centered = cuts is not None and CENTERED in json.loads(cuts[0])
    # The same pick as the cold bar status reads: the newest of the kind the cuts say.
    return next((v for v in cold if bool(CENTERED_SUFFIX.search(v)) == centered), None)


def migration_line(conn: sqlite3.Connection, held: int) -> str:
    version = store_bar_version(conn)
    # The store alone cannot see the configured learned model or cuts, so the line names the bar it counted under;
    # `discovery status` gives the count under the bar in use.
    above = (f"{held_above_bar(conn, version):,} above the bar {version}, as the store records it; "
             "discovery status counts them under the bar in use") if version else "no bar yet"
    return (f"discovery store: held out of weekly triage: {held:,} papers the old two-year look-back pulled in "
            f"({above}); they wait for explore")


__all__ = ["LOOKBACK_PAPERS", "PUB_DAY", "held_above_bar", "held_count", "held_ids", "hold_lookback",
           "lookback_papers", "migration_line", "release_held", "store_bar_version"]
