"""The nightly collect: what each feed has fetched through, and the real run taking up what the nights collected.

A collect-only run (`discovery run --collect-only`, kind `dry_run` in `runs`, with `collect` set in its counts)
fetches, stores, enriches, looks up published versions and scores, every night, so the weekly real run mostly
triages. It never moves the weekly window: only a real run's start does (run.window_for).

Each date-windowed feed (journal, author, europepmc, preprint, topic, keyword) keeps the day it was last fetched
through, in `store_state` (`collected_through:<feed>`). A collect-only or real run asks that feed from that day
less the overlap (indexes are late) instead of from the window's start, when that is later, and moves the day to
today once the feed is done without error. The seed feeds keep their own per-seed records (`findpapers_seeds`),
and the alert and recommendation feeds are not windowed by date, so they are left as they are.

A collect-only run's sightings make a paper due as a real run's do (store.DUE_SIGHTING), so the hand flow
(collect-only, then triage, then the note) triages what the nights collected. The real run takes them up before it
fetches: the sightings of every collect-only run since the last ok real run are given the real run's
id, so triage, the release of held papers and the learned fit's week see them as this week's. The nights' `runs`
rows stay; the real run's counts record how many nights collected for it.
"""

import json
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from .feeds import Window
from .store import set_state, state_value

DATED_FEEDS = ("journal", "author", "europepmc", "preprint", "topic", "keyword")
_KEY = "collected_through:"
COLLECT = "collect"            # the flag in a collect-only run's counts


def collected_through(conn: Optional[sqlite3.Connection], feed: str) -> Optional[date]:
    if conn is None:
        return None
    value = state_value(conn, _KEY + feed)
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def feed_window(conn: Optional[sqlite3.Connection], feed: str, window: Window, overlap_days: int,
                since_given: bool) -> Window:
    """The window this feed is asked for: from its collected-through day less the overlap when that is later than
    the run's start (never with --since, which asks for exactly what it says)."""
    if since_given or feed not in DATED_FEEDS:
        return window
    through = collected_through(conn, feed)
    if through is None:
        return window
    start = max(window.start, through - timedelta(days=overlap_days))
    return Window(min(start, window.end), window.end)


def mark_collected(conn: sqlite3.Connection, feed: str, through: date) -> None:
    """The feed is fetched through this day (no commit)."""
    if feed in DATED_FEEDS:
        set_state(conn, _KEY + feed, through.isoformat())


def nights_since(conn: sqlite3.Connection, start: Optional[datetime]) -> List[str]:
    """The collect-only runs that started after `start` (the last ok real run), oldest first; all of them with no
    real run yet."""
    rows = conn.execute("SELECT run_id, start, counts FROM runs WHERE kind = 'dry_run' ORDER BY start").fetchall()
    out = []
    for r in rows:
        try:
            counts = json.loads(r["counts"] or "{}")
        except ValueError:
            continue
        if counts.get(COLLECT) and (start is None or datetime.fromisoformat(r["start"]) > start):
            out.append(str(r["run_id"]))
    return out


def adopt_nights(conn: sqlite3.Connection, run_id: str, last_real_start: Optional[datetime]) -> Dict[str, Any]:
    """Gives the real run the sightings of the nights since the last real run; returns what its counts record."""
    nights = nights_since(conn, last_real_start)
    if not nights:
        return {"nights": 0}
    marks = ", ".join("?" * len(nights))
    moved = conn.execute(f"UPDATE sightings SET run_id = ? WHERE run_id IN ({marks})", [run_id, *nights]).rowcount
    first = conn.execute(f"SELECT MIN(start) FROM runs WHERE run_id IN ({marks})", nights).fetchone()[0]
    conn.commit()
    return {"nights": len(nights), "sightings": int(moved or 0), "from": first, "runs": nights}


def nights_line(collected: Optional[Dict[str, Any]]) -> List[str]:
    """The note footer's line on the nights that collected for this run."""
    if not collected or not collected.get("nights"):
        return []
    n = int(collected["nights"])
    return [f"Collected over {n} night{'s' if n != 1 else ''} before this run "
            f"({int(collected.get('sightings', 0)):,} sightings taken up)."]


def week_start(conn: sqlite3.Connection, run_id: str, start: str) -> str:
    """The start of a real run's week: the first night that collected for it, else the run's own start."""
    row = conn.execute("SELECT counts FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    try:
        first = (json.loads(row[0] or "{}").get("collected") or {}).get("from") if row else None
    except ValueError:
        first = None
    return str(first) if first and str(first) < start else start


__all__ = ["COLLECT", "DATED_FEEDS", "adopt_nights", "collected_through", "feed_window", "mark_collected",
           "nights_line", "nights_since", "week_start"]
