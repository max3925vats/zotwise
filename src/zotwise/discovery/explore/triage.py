"""`zotwise discovery explore triage NAME`: the run's papers above the bar in use, highest score first, through
paper-triage, in chunks, resumable.

A paper already triaged (by the weekly run, the backlog, another explore run) is never triaged again, nor one
in the library, cut, or failed twice under this prompt. It runs on the subscription under the triage task's
[usage] caps (a cap stops it, exit 3), or on the Batch API with `--route batch_api` (off by default, as for the
other triage). It never competes with the weekly run: it does not start, nor start another chunk, inside the
window kept free for it (from 30 minutes before the weekly run's start to 12 hours after), and it gives way between
chunks to a scheduled run waiting for the discovery lock. Stopped, it continues where it stopped when started
again. The note is rewritten after every chunk.
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import AbstractSet, Callable, List, Optional, Sequence

from ...config import Config
from ..triage.store import FAILS_TO_GIVE_UP

CHUNK = 100
BEFORE_WEEKLY = timedelta(minutes=30)
AFTER_WEEKLY = timedelta(hours=12)


def explore_rows(conn: sqlite3.Connection, name: str, version: str, phash: str,
                 skip: AbstractSet[int]) -> List[sqlite3.Row]:
    """The run's kept papers still to triage, above the bar under `version`, highest score first."""
    rows = conn.execute(
        "SELECT c.*, s.score, s.above_bar FROM candidates c JOIN scores s USING (cand_id) WHERE s.model_version = ? "
        "AND s.above_bar = 1 AND c.in_library = 0 "
        "AND c.cand_id IN (SELECT cand_id FROM explore_papers WHERE name = ? AND dropped IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
        "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
        "AND f.fails >= ?) ORDER BY s.score DESC, c.cand_id", (version, name, phash, FAILS_TO_GIVE_UP)).fetchall()
    return [r for r in rows if int(r["cand_id"]) not in skip]


def weekly_window(cfg: Config, now: datetime) -> Optional[str]:
    """The window kept free for the weekly run, in words, when `now` (aware, local) falls inside it; else None."""
    run = cfg.weekly_run
    local = now.astimezone()
    days = (local.weekday() - run.weekday_number % 7 + 1) % 7      # weekday_number counts from Sunday = 0
    start = local.replace(hour=run.hour, minute=run.minute, second=0, microsecond=0) - timedelta(days=days)
    for begin in (start - timedelta(days=7), start, start + timedelta(days=7)):
        lo, hi = begin - BEFORE_WEEKLY, begin + AFTER_WEEKLY
        if lo <= local < hi:
            return (f"the weekly run's window ({run.weekday} {run.time}, kept free from 30 minutes before to 12 "
                    f"hours after; ends {hi.strftime('%a %H:%M')})")
    return None


@dataclass
class Gate:
    """Why the next chunk may not start; checked before each one."""

    cfg: Config
    waiter: Callable[[], Optional[str]]          # who waits for the discovery lock, if anyone
    clock: Callable[[], datetime]

    def stop(self) -> Optional[str]:
        window = weekly_window(self.cfg, self.clock())
        if window:
            return f"inside {window}"
        who = self.waiter()
        return f"gave way to {who.strip()}, waiting for the discovery lock" if who else None


def chunks(rows: Sequence[sqlite3.Row], size: int = CHUNK) -> List[List[sqlite3.Row]]:
    return [list(rows[i:i + size]) for i in range(0, len(rows), size)]


__all__ = ["CHUNK", "Gate", "chunks", "explore_rows", "weekly_window"]
