"""One candidate merged into another: a preprint into its published version, so the two are one paper.

Rows that belong to the paper move to the published candidate: sightings, `shown` rows (a note listed it),
backlog batch memberships, alert listings, trial samples, trial verdicts and reading ticks. A label or a triage verdict moves only when the published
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
    ("trial_samples", ("name",)), ("trial_verdicts", ()), ("reading_ticks", ("list",)))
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


__all__ = ["merge_candidates"]
