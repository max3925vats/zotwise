"""Scoring again what the published-version lookup changed.

The lookup runs after scoring (preprints.py), so the candidates it creates (a published version stored for the
first time) have no score yet, and those it merges a preprint into gain the preprint's sightings, which the
score reads. Only those are scored again: their rows under the cold version and, when a learned score is in use,
under its version are dropped and written afresh. Scoring a few candidates takes seconds.
"""

import sqlite3
from datetime import datetime
from typing import AbstractSet, Any, Dict, Optional, Sequence

from ..config import Config
from ..net.http import JsonClient
from ..related.embeddings import EmbedderFactory
from .bars import Bar
from .fit.weekly import score_learned
from .prefilter import score_candidates
from .store import slimmed


def rescore(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], client: Optional[JsonClient],
            now: datetime, factory: Optional[EmbedderFactory], ids: Sequence[int], cold: Optional[Bar],
            learned: Optional[Bar], skip: AbstractSet[int]) -> int:
    """Scores these candidates again under the cold version and the learned one in use; returns how many."""
    # A seen record keeps its last score row as the record of why it was slimmed; scoring skips it, so dropping
    # that row here would leave it with none.
    todo = sorted({int(i) for i in ids} - set(skip) - slimmed(conn))
    if not todo or cold is None:
        return 0
    versions = [cold.model_version] + ([learned.model_version] if learned is not None else [])
    marks = ", ".join("?" * len(todo))
    for version in versions:
        conn.execute(f"DELETE FROM scores WHERE model_version = ? AND cand_id IN ({marks})", [version, *todo])
    conn.commit()
    score_candidates(cfg, conn, items, client, now, factory, only=frozenset(todo))
    if learned is not None:
        score_learned(cfg, conn, items, learned, None, set(skip), now, factory, cold.model_version)
    return len(todo)


__all__ = ["rescore"]
