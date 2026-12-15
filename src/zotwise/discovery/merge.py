"""One candidate merged into another: a preprint into its published version, so the two are one paper.

Rows that belong to the paper move to the published candidate: sightings, `shown` rows (a note listed it),
backlog batch memberships, alert listings, trial samples, trial verdicts, reading ticks, the hold out of weekly
triage, the record of its Zotero add and its explore memberships (left behind, they would point at no paper: the
hold and the add would be lost to the paper and still counted). A label or a triage verdict moves only when the published
candidate has none of its own (its own judgement wins). Scores and failed-triage counts are the preprint's own
and are dropped: the published candidate is scored and triaged as itself. The preprint's row then goes. What
moved is counted per table, for the run's report.
"""

import json
import sqlite3
from collections import Counter
from typing import Tuple

# (table, key columns besides cand_id): rows move unless the published candidate has the same key already.
_MOVE: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("sightings", ("feed", "detail")), ("shown", ("note_date",)), ("backlog_members", ("batch_no",)),
    ("trial_samples", ("name",)), ("trial_verdicts", ()), ("reading_ticks", ("list",)),
    ("held_for_explore", ()), ("zotero_adds", ()), ("explore_papers", ("name", "seed_doi", "source")))
_DROP = ("scores", "triage_failures")


def _exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _in_pending_batch(conn: sqlite3.Connection, cid: int) -> bool:
    if not _exists(conn, "triage_batches"):
        return False
    for (ids,) in conn.execute("SELECT cand_ids FROM triage_batches WHERE status IN ('submitted', 'submitting')"):
        if cid in json.loads(ids or "[]"):
            return True
    return False


def merge_candidates(conn: sqlite3.Connection, src: int, dst: int, moved: Counter) -> None:
    """Moves the preprint candidate `src` into `dst` (module docstring) and deletes `src`. No commit. A preprint in a
    Batch API request still out is left as it is (its verdict must find it), counted, and merged by a later store."""
    if src == dst:
        return
    if _in_pending_batch(conn, src):
        moved["merges waiting for a batch"] += 1
        return
    for table, keys in _MOVE:
        if not _exists(conn, table):
            continue
        cur = conn.execute(f"UPDATE OR IGNORE {table} SET cand_id = ? WHERE cand_id = ?", (dst, src))
        moved[table] += cur.rowcount
        conn.execute(f"DELETE FROM {table} WHERE cand_id = ?", (src,))      # the ones dst had already
    for table in ("labels", "triage"):
        if not _exists(conn, table):
            continue
        if conn.execute(f"SELECT 1 FROM {table} WHERE cand_id = ?", (dst,)).fetchone() is None:
            cur = conn.execute(f"UPDATE {table} SET cand_id = ? WHERE cand_id = ?", (dst, src))
            moved[table] += cur.rowcount
        else:
            cur = conn.execute(f"DELETE FROM {table} WHERE cand_id = ?", (src,))
            moved[f"{table} kept on the published"] += cur.rowcount
    for table in _DROP:
        if _exists(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE cand_id = ?", (src,))
    cur = conn.execute("UPDATE alert_listings SET cand_id = ? WHERE cand_id = ?", (dst, src))
    moved["alert_listings"] += cur.rowcount
    conn.execute("DELETE FROM candidates WHERE cand_id = ?", (src,))
    moved["candidates merged"] += 1


# The tables a merge before them left pointing at a deleted candidate.
_ONCE_LEFT = ("held_for_explore", "zotero_adds", "explore_papers")


def drop_left_behind(conn: sqlite3.Connection) -> int:
    """Deletes the rows of `_ONCE_LEFT` whose candidate no longer exists, left by merges made before those tables
    moved with a merge; returns how many. Where they belonged cannot be read back (the merged-away row is gone and
    nothing records which candidate took it in), and the paper they meant is the kept candidate, whose own rows
    stand. No commit."""
    dropped = 0
    for table in _ONCE_LEFT:
        if not _exists(conn, table):
            continue
        cur = conn.execute(f"DELETE FROM {table} WHERE cand_id IS NOT NULL AND cand_id NOT IN "
                           f"(SELECT cand_id FROM candidates)")
        dropped += int(cur.rowcount or 0)
    return dropped


__all__ = ["drop_left_behind", "merge_candidates"]
