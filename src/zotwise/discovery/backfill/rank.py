"""`discovery backfill rank`: enrich and score the backfill-only candidates
under the current weekly model version and bar, the cuts that are on applied: `backlog rank` with the backfill's
set, plus counts per month of publication."""

import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set

from ...config import Config
from ...net.http import JsonClient
from ...related.embeddings import EmbedderFactory
from ..backlog.rank import RankReport, rank
from ..run import BACKFILL
from ..store import BACKFILL_MONTH, backfill_only


def months_of(conn: sqlite3.Connection) -> Dict[int, Set[str]]:
    """Each candidate's backfill months: the months of the backfill runs that sighted it."""
    out: Dict[int, Set[str]] = {}
    for cand_id, month in conn.execute(
            f"SELECT DISTINCT g.cand_id, {BACKFILL_MONTH} FROM sightings g "
            "JOIN runs r ON r.run_id = g.run_id WHERE r.kind = ?", (BACKFILL,)):
        out.setdefault(int(cand_id), set()).add(str(month))
    return out


def backfill_rank(conn: sqlite3.Connection, cfg: Config, items: Sequence[Dict[str, Any]],
                  client: Optional[JsonClient], now: datetime,
                  factory: Optional[EmbedderFactory] = None) -> RankReport:
    """Scores the backfill-only candidates; `client` None skips enrichment (`--no-enrich`)."""
    report = rank(conn, cfg, items, client, now, factory, ours=backfill_only(conn), name="backfill")
    ours = set(report.ids)
    scored, above = set(report.scored_ids), set(report.above_ids)
    counts: Dict[str, List[int]] = {}
    for cand_id, months in months_of(conn).items():
        if cand_id not in ours:
            continue
        for month in months:
            row = counts.setdefault(month, [0, 0, 0])
            row[0] += 1
            row[1] += cand_id in scored
            row[2] += cand_id in above
    report.months = counts
    return report


__all__ = ["backfill_rank", "months_of"]
