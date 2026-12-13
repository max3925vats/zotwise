"""What is waiting for weekly triage, read without writing anything.

`due_now` counts what `discovery triage` would take now, with the same query (triage/inputs.due_rows), the same
score in use and the same papers left out (the cuts that are on, and batches still pending), so status, the run's
check and triage never disagree. It opens nothing and creates no table: on a store from before triage's tables, or
before any bar, it says so by returning None.
"""

import sqlite3
from pathlib import Path
from typing import Optional

from ..config import Config
from ..experiment.plan import skill_hash
from .bars import active_model
from .cuts import alerts_feed_on, excluded
from .triage.inputs import due_rows, prompt_hash
from .triage.store import in_pending
from .triage.subscription import TRIAGE_SKILL_DIR, skill_missing, skill_version


def due_now(cfg: Config, conn: Optional[sqlite3.Connection], skill_dir: Path = TRIAGE_SKILL_DIR) -> Optional[int]:
    """Papers due for weekly triage now; None when it cannot be told (no store, no bar, no pinned skill)."""
    if conn is None or skill_missing(skill_dir):
        return None
    try:
        bar = active_model(conn, cfg)
        if bar is None:
            return None
        removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude),
                           alerts_feed_on(cfg))
        skip = set(removal.union(cfg.discovery_cuts)) | in_pending(conn, "triage")
        phash = prompt_hash(skill_hash(skill_dir), skill_version(skill_dir))
        return len(due_rows(conn, bar.model_version, phash, skip))
    except sqlite3.OperationalError:
        return None         # a read-only store from before a table this needs


def due_line(cfg: Config, conn: Optional[sqlite3.Connection]) -> str:
    n = due_now(cfg, conn)
    if n is None:
        return "Due for weekly triage: unknown (no store, no bar or no triage tables yet)"
    return f"Due for weekly triage: {n:,} (above the bar or a Scholar Alert, not triaged, not held, not backlog-only)"


__all__ = ["due_line", "due_now"]
