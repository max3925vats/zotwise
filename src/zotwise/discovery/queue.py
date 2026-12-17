"""What is waiting for weekly triage, read without writing anything.

`due_now` counts what `discovery triage` would take now, with the same query (triage/inputs.due_rows), the same
score in use and the same papers left out (the cuts that are on, and batches still pending), so status, the run's
check and triage never disagree. The explore-only and backlog counts leave out the same cut papers, for every
screen (`discovery status`, control status and the app). The cut set reads the whole store, so a screen that
counts several lines works it out once (`cut_removal`, `cut_ids`) and passes it as `gone`. It opens nothing and
creates no table: on a store from before triage's tables, or
before any bar, it says so by returning None.
"""

import sqlite3
from pathlib import Path
from typing import AbstractSet, Any, Dict, Optional, Set

from ..config import Config
from ..experiment.plan import skill_hash
from .bars import active_model
from .cuts import Removal, alerts_feed_on, excluded
from .lookback import held_above_bar, held_count
from .store import not_weekly_sighted, slimmed
from .store import explore_only as explore_sighted
from .triage.inputs import due_rows, prompt_hash
from .triage.store import in_pending
from .triage.subscription import TRIAGE_SKILL_DIR, skill_missing, skill_version


def due_now(cfg: Config, conn: Optional[sqlite3.Connection], skill_dir: Path = TRIAGE_SKILL_DIR,
            gone: Optional[AbstractSet[int]] = None) -> Optional[int]:
    """Papers due for weekly triage now; None when it cannot be told (no store, no bar, no pinned skill). `gone`:
    the cut set when the caller has it already."""
    if conn is None or skill_missing(skill_dir):
        return None
    try:
        bar = active_model(conn, cfg)
        if bar is None:
            return None
        if gone is None:
            removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude),
                               alerts_feed_on(cfg))
            gone = removal.union(cfg.discovery_cuts)
        skip = set(gone) | in_pending(conn, "triage")
        phash = prompt_hash(skill_hash(skill_dir), skill_version(skill_dir))
        return len(due_rows(conn, bar.model_version, phash, skip))
    except sqlite3.OperationalError:
        return None         # a read-only store from before a table this needs


def due_line(cfg: Config, conn: Optional[sqlite3.Connection], skill_dir: Path = TRIAGE_SKILL_DIR,
             gone: Optional[AbstractSet[int]] = None) -> str:
    if skill_missing(skill_dir):
        # Named on its own: the store and the bar may be fine, and the fix is to pin the skill.
        return f"Due for weekly triage: unknown (no pinned paper-triage skill: {skill_dir} has no SKILL.md)"
    n = due_now(cfg, conn, skill_dir, gone)
    if n is None:
        return "Due for weekly triage: unknown (no store, no bar or no triage tables yet)"
    # Every condition of the query, so the line is not read as everything above the bar.
    return (f"Due for weekly triage: {n:,} (above the bar in use or a weekly Scholar Alert, seen by a weekly run, "
            f"outside the library, not triaged, not held, not cut, not in a pending batch)")


def _bar_version(cfg: Config, conn: sqlite3.Connection) -> Optional[str]:
    try:
        bar = active_model(conn, cfg)
    except sqlite3.OperationalError:
        return None
    return bar.model_version if bar else None


def held_explore_run(conn: sqlite3.Connection) -> Optional[str]:
    """The explore run the held papers became (`explore migrate` makes them one): the run that keeps most of them;
    None when no explore run holds any."""
    try:
        row = conn.execute("SELECT p.name FROM explore_papers p JOIN held_for_explore h USING (cand_id) "
                           "WHERE p.dropped IS NULL GROUP BY p.name ORDER BY COUNT(DISTINCT p.cand_id) DESC, p.name "
                           "LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None         # no explore tables yet, or a store from before the hold
    return str(row[0]) if row else None


def held_out(cfg: Config, conn: Optional[sqlite3.Connection]) -> Dict[str, Any]:
    """Papers held out of weekly triage: how many, how many above the bar in use (as triage uses it), and the
    explore run they belong to (None before the migrate). The held rows stay after the migrate, since they are what
    keeps these papers out of the weekly queue."""
    if conn is None:
        return {"held": 0, "above_bar": 0, "explore_run": None}
    held = held_count(conn)
    version = _bar_version(cfg, conn) if held else None
    return {"held": held, "above_bar": held_above_bar(conn, version) if version else 0,
            "explore_run": held_explore_run(conn) if held else None}


def _outside_library(conn: sqlite3.Connection, ids: Set[int]) -> Set[int]:
    """`ids` less library papers and seen records: a seen record waits for nothing, so no line counts it."""
    library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    return ids - library - slimmed(conn)


def explore_only_ids(conn: Optional[sqlite3.Connection]) -> Set[int]:
    """Candidates outside the library whose every sighting is from an explore run: each explore run triages its
    own, and an explore sighting never makes a paper due."""
    if conn is None:
        return set()
    try:
        return _outside_library(conn, explore_sighted(conn))
    except sqlite3.OperationalError:
        return set()        # a store from before these tables, opened read-only


def backlog_only_ids(conn: Optional[sqlite3.Connection]) -> Set[int]:
    """Candidates outside the library with no weekly sighting and at least one backlog or backfill one (an explore
    sighting beside it included: the backlog's triage can reach the paper)."""
    if conn is None:
        return set()
    try:
        return _outside_library(conn, not_weekly_sighted(conn) - explore_sighted(conn))
    except sqlite3.OperationalError:
        return set()


def cut_removal(cfg: Config, conn: Optional[sqlite3.Connection]) -> Optional[Removal]:
    """What each cut that is on removes; None with no store, or on a read-only store from before the columns a
    cut reads."""
    if conn is None:
        return None
    try:
        return excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude),
                        alerts_feed_on(cfg))
    except sqlite3.OperationalError:
        return None


def cut_ids(cfg: Config, conn: Optional[sqlite3.Connection]) -> Set[int]:
    """The candidates the cuts that are on remove, as the weekly queue and the cut lines leave them out."""
    if conn is None or not cfg.discovery_cuts:
        return set()
    removal = cut_removal(cfg, conn)
    return set() if removal is None else set(removal.union(cfg.discovery_cuts))


def explore_only(conn: Optional[sqlite3.Connection], cfg: Config, gone: Optional[AbstractSet[int]] = None) -> int:
    """Explore-only papers not removed by a cut that is on: every screen counts them here, so they agree. `gone`:
    the cut set when the caller has it already."""
    return len(explore_only_ids(conn) - set(cut_ids(cfg, conn) if gone is None else gone))


def backlog_only(conn: Optional[sqlite3.Connection], cfg: Config, gone: Optional[AbstractSet[int]] = None) -> int:
    """Backlog and backfill papers not removed by a cut that is on: every screen counts them here. `gone`: the cut
    set when the caller has it already."""
    return len(backlog_only_ids(conn) - set(cut_ids(cfg, conn) if gone is None else gone))


__all__ = ["backlog_only", "backlog_only_ids", "cut_ids", "cut_removal", "due_line", "due_now", "explore_only", "explore_only_ids",
           "held_explore_run", "held_out"]
