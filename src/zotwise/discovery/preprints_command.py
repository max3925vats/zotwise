"""`discovery preprints published`: the one-time catch-up, every stored preprint never looked up for a published
version (preprints.py), in the order stored: those above the bar under the score in use, and library preprints.

- No option: the pass, under the discovery lock. It commits chunk by chunk and is resumable (run again, it carries
  on with the preprints still never looked up). It gives way to a scheduled run waiting for the discovery lock, as
  the backlog match does, and stops cleanly on the OpenAlex daily budget or a Crossref block. A progress line every
  PROGRESS_EVERY chunks gives how far it is and the time left at this pass's rate.
- `--limit N`: at most N preprints this pass (a trial).
- `--dry-run`: how many are due and what the pass would ask, from the rate of the passes so far; no network.
- `--status`: how far the catch-up is, read-only.

Each pass adds its preprints and seconds to `backlog_state` (key `preprint_catchup`), for the estimate.
"""

import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Sequence, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..lock import DISCOVERY, run_locked, wanted_by
from .bars import active_model
from .cuts import alerts_feed_on, excluded
from .preprints import CHUNK, PublishedStats, all_preprints, catchup_due, finder_for, look_up
from .published import PreprintFinder
from .store import open_store, open_store_readonly, store_path

PROGRESS_EVERY = 10           # chunks between progress lines
STATE_KEY = "preprint_catchup"
NAME = "discovery preprints published"


class _GiveWay(Exception):
    pass


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.0f} min"


def progress_line(done: int, total: int, this_run: int, elapsed: float) -> str:
    """`preprints: N of M looked up (P%)`, with the time left at this pass's rate once it has one."""
    share = 100.0 * done / total if total else 100.0
    line = f"preprints: {done:,} of {total:,} looked up ({share:.1f}%)"
    if this_run and elapsed > 0:
        line += f", about {_hours((total - done) * elapsed / this_run)} left at this rate"
    return line


def _state(conn: sqlite3.Connection) -> Dict[str, Any]:
    try:
        row = conn.execute("SELECT value FROM backlog_state WHERE key = ?", (STATE_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return {}
    return json.loads(row[0]) if row and row[0] else {}


def _record(conn: sqlite3.Connection, stats: PublishedStats) -> None:
    state = _state(conn)
    state.update(passes=int(state.get("passes", 0)) + 1, preprints=int(state.get("preprints", 0)) + stats.checked,
                 seconds=float(state.get("seconds", 0.0)) + stats.seconds)
    conn.execute("INSERT OR REPLACE INTO backlog_state (key, value) VALUES (?, ?)", (STATE_KEY, json.dumps(state)))
    conn.commit()


def _skip(cfg: Config, conn: sqlite3.Connection) -> frozenset:
    removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    return frozenset(removal.union(cfg.discovery_cuts))


def version_in_use(cfg: Config, conn: sqlite3.Connection) -> Optional[str]:
    """The score in use (learned or cold), whose above-the-bar papers the catch-up takes; None before any bar."""
    bar = active_model(conn, cfg)
    return None if bar is None else bar.model_version


def counts(cfg: Config, conn: sqlite3.Connection) -> Tuple[int, int]:
    """(preprints looked up, preprints in all): those the catch-up would ever take (above the bar or in the
    library)."""
    skip, version = _skip(cfg, conn), version_in_use(cfg, conn)
    total = all_preprints(conn, skip, version)
    return total - len(catchup_due(conn, skip, version)), total


def _rate_line(state: Dict[str, Any], due: int) -> str:
    asked, seconds = int(state.get("preprints", 0)), float(state.get("seconds", 0.0))
    if not asked or seconds <= 0:
        return "  no pass yet: a trial (--limit 300) gives the rate for the whole catch-up"
    return (f"  rate so far: {asked:,} preprints in {_hours(seconds)} over {state.get('passes', 0)} passes; "
            f"the {due:,} left take about {_hours(due * seconds / asked)}")


def _status(cfg: Config, out: Optional[TextIO]) -> int:
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert(f"{NAME}: no discovery store yet", out)
        return 1
    try:
        try:
            done, total = counts(cfg, conn)
        except sqlite3.OperationalError:
            alert(f"{NAME}: the store is from before the lookup columns; any write to it adds them", out)
            return 1
        say(progress_line(done, total, 0, 0.0), out)
        say(_rate_line(_state(conn), total - done), out)
    finally:
        conn.close()
    return 0


def _dry_run(cfg: Config, args: Any, out: Optional[TextIO]) -> int:
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert(f"{NAME}: no discovery store yet", out)
        return 1
    try:
        due = catchup_due(conn, _skip(cfg, conn), version_in_use(cfg, conn))
        n = len(due) if args.limit is None else min(args.limit, len(due))
        arxiv = sum(1 for r in due[:n] if str(r["doi"]).startswith("10.48550/"))
        say(f"{NAME} (dry run): {len(due):,} preprints above the bar or in the library never looked up; this pass "
            f"would take {n:,}, nothing is sent",
            out)
        say(f"  OpenAlex: about {-(-n // CHUNK)} batched requests; arXiv: {arxiv:,} IDs in about "
            f"{-(-arxiv // 50)} requests; the others one request per preprint at most (bioRxiv, the Crossref "
            "relation, the title search)", out)
        say(_rate_line(_state(conn), n), out)
    finally:
        conn.close()
    return 0


def run_catchup(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], finder: PreprintFinder,
                limit: Optional[int], say_line: Callable[[str], None],
                clock: Callable[[], float] = time.monotonic) -> Tuple[PublishedStats, Optional[str], int, int]:
    """One pass: (stats, the lock waiter it gave way to, looked up, total)."""
    rows = catchup_due(conn, _skip(cfg, conn), version_in_use(cfg, conn))
    rows = rows if limit is None else rows[:limit]
    before, total = counts(cfg, conn)
    chunks, t0 = [0], clock()
    stats = PublishedStats()

    def after_chunk() -> None:
        chunks[0] += 1
        if chunks[0] % PROGRESS_EVERY == 0:
            say_line(progress_line(before + stats.checked, total, stats.checked, clock() - t0))
        holder = wanted_by(cfg.data_dir, DISCOVERY)
        if holder:
            raise _GiveWay(holder)

    gave_way: Optional[str] = None
    try:
        look_up(conn, finder, rows, items, lambda: datetime.now(timezone.utc), after_chunk, stats, clock)
    except _GiveWay as exc:
        gave_way = str(exc)
    _record(conn, stats)
    done, total = counts(cfg, conn)
    return stats, gave_way, done, total


def _pass(cfg: Config, items: Sequence[Dict[str, Any]], args: Any, out: Optional[TextIO],
          budget: Callable[[], str], finder: Optional[PreprintFinder] = None) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        stats, gave_way, done, total = run_catchup(cfg, conn, items, finder or finder_for(cfg), args.limit,
                                                   lambda line: say(line, out))
    finally:
        conn.close()
    for line in stats.lines(f"{NAME} ({stats.checked:,} in {stats.seconds / 60:.1f} min)"):
        say(line, out)
    say("  requests: " + (", ".join(f"{k} {v}" for k, v in sorted(stats.requests.items())) or "none"), out)
    say(progress_line(done, total, stats.checked, stats.seconds), out)
    say(budget(), out)
    if gave_way:
        say(f"Gave way to another zotwise run waiting for the discovery lock ({gave_way}); progress is stored, run "
            f"`{NAME}` again to resume.", out)
        return 0
    if stats.stopped:
        alert(f"Stopped: {stats.stopped}; run again to carry on (after the OpenAlex reset, for a budget stop)", out)
        return 1
    if stats.left:
        alert(f"{stats.left} preprints were left (a service did not answer); run again to carry on", out)
        return 1
    return 0


def preprints_command(cfg: Config, items: Sequence[Dict[str, Any]], args: Any, out: Optional[TextIO],
                      budget: Callable[[], str], finder: Optional[PreprintFinder] = None) -> int:
    """`budget` gives the OpenAlex budget line (the weekly run's); `finder` None builds the live lookup."""
    if args.what != "published":
        alert("discovery preprints: the only action is `preprints published`", out)
        return 2
    if args.limit is not None and args.limit < 1:
        alert(f"{NAME}: --limit must be at least 1", out)
        return 2
    if getattr(args, "preprints_status", False):
        return _status(cfg, out)
    if args.dry_run:
        return _dry_run(cfg, args, out)
    return run_locked(cfg.data_dir, (DISCOVERY,), f"{NAME} {args.run_id}", lambda: _pass(cfg, items, args, out, budget, finder),
                      lambda m: alert(m, out))


__all__ = ["NAME", "PROGRESS_EVERY", "counts", "preprints_command", "progress_line", "run_catchup"]
