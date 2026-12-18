"""The learned score in a real weekly run: when it fits and when it switches.

In the scoring step, after the cold scores: fit when the labels allow and decide (decide.py), then, when a
learned model is in use, score the weekly candidates not yet scored under it (score = probability, `above_bar` =
score at or above its bar, for both kinds). Every weekly candidate also keeps its cold `scores` row, so the
footer gives both shares. The version in use is what the run's counts, triage order and note follow.

A dry run, `discovery score`, backlog and backfill never come here.

With the boosted model in use (`discovery_learned_model = "boosted"`), it is never stored: the candidates are
scored by this run's boosted refit, under the version and bar of the fit in use. A run whose fit failed then
falls back to the cold score.
"""

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Set

from ...config import Config
from ...net.http import JsonClient
from ...related.embeddings import EmbedderFactory
from ..bars import Bar, learned_in_use
from ..outcome import GOOD_RUN
from ..prefilter import unscored
from .data import feature_matrix
from .decide import RUN, FitOutcome, fit_and_decide
from .result import BOOSTED, ModelResult, predict
from .week import fresh_features

logger = logging.getLogger(__name__)


@dataclass
class LearnedStep:
    version: str                         # the version in use: learned or cold
    line: str                            # "Score in use: ..."
    outcome: Optional[FitOutcome] = None
    scored: int = 0                      # candidates scored under the learned version this run
    notes: List[str] = field(default_factory=list)

    def counts(self) -> Dict[str, Any]:
        o = self.outcome
        got: Dict[str, Any] = {"version": self.version, "line": self.line, "scored": self.scored}
        if o is not None:
            got.update(fit_id=o.fit_id, qualifies=o.qualifies, reason=o.reason, active=o.active, error=o.error)
        return got


def _pct(share: Optional[float]) -> str:
    return "-" if share is None else f"{round(100 * share)} percent"


def _in_use_line(conn: sqlite3.Connection, bar: Bar) -> str:
    row = conn.execute("SELECT * FROM fits WHERE fit_id = ?", (bar.model_version,)).fetchone()
    since = str(row["active_from"])[:10] if row is not None else "?"
    if row is None:
        return f"Score in use: {bar.model_version} since {since}"
    return (f"Score in use: {bar.model_version} since {since}; recall {row['oof_recall']:.2f} at its bar; "
            f"last week above the bar: learned {_pct(row['share_learned'])}, cold {_pct(row['share_cold'])}")


def cold_line(cfg: Config, o: Optional[FitOutcome]) -> str:
    """The footer line while the cold score is in use."""
    off = "discovery_learned is off; " if cfg.discovery_learned == "off" else ""
    if o is None:
        return f"Score in use: cold ({off.rstrip('; ')})" if off else "Score in use: cold"
    if not o.fitted:
        why = o.error or ""
        return f"Score in use: cold ({off}learned fit: {o.eligibility.line()}; {why})"
    assert o.result is not None
    p = o.result.primary
    state = "qualifies" if o.qualifies else f"does not qualify: {o.reason}"
    return (f"Score in use: cold ({off}learned fit {o.fit_id}: {o.eligibility.line()}; recall {p.recall:.2f} at its "
            f"bar; last week above the bar: learned {_pct(o.share_learned)}, cold {_pct(o.share_cold)}; {state})")


def _probabilities(conn: sqlite3.Connection, bar: Bar, o: Optional[FitOutcome], X: Any) -> Optional[Any]:
    row = conn.execute("SELECT model, model_kind FROM fits WHERE fit_id = ?", (bar.model_version,)).fetchone()
    if row is not None and row["model_kind"] != BOOSTED and row["model"]:
        return predict(json.loads(row["model"]), X)
    primary: Optional[ModelResult] = o.result.primary if o is not None and o.result is not None else None
    if primary is None or primary.kind != BOOSTED:
        return None
    return primary.predict(X)


def _since_last_run(conn: sqlite3.Connection) -> Optional[str]:
    """The start of the last good run of kind `run`, ok or partial (this run's row is written after scoring); None
    before any."""
    row = conn.execute(f"SELECT start FROM runs WHERE kind = 'run' AND {GOOD_RUN} ORDER BY start DESC LIMIT 1"
                       ).fetchone()
    return None if row is None else str(row[0])


def _cold_above(conn: sqlite3.Connection, version: str, ids: Sequence[int]) -> Set[int]:
    out: Set[int] = set()
    for start in range(0, len(ids), 500):
        chunk = list(ids[start:start + 500])
        out |= {int(r[0]) for r in conn.execute(
            f"SELECT cand_id FROM scores WHERE model_version = ? AND above_bar = 1 AND cand_id IN "
            f"({', '.join('?' * len(chunk))})", [version, *chunk])}
    return out


def learned_score_rows(conn: sqlite3.Connection, bar: Bar, o: Optional[FitOutcome], ids: Sequence[int],
                       feats: Sequence[Dict[str, Any]], old: AbstractSet[int], cold_version: Optional[str],
                       stamp: str) -> Optional[List[Any]]:
    """`scores` rows under the learned bar (score = probability); None when the model cannot score (a boosted
    model with no refit at hand). A paper in `old` is above the learned bar only if it was above the cold bar
    (`cold_version`) too, so a learned score never lifts a whole history into triage at once."""
    if not ids:
        return []
    probs = _probabilities(conn, bar, o, feature_matrix(feats))
    if probs is None:
        return None
    threshold = bar.title_abstract
    assert threshold is not None
    cold_ok = _cold_above(conn, cold_version, sorted(old)) if cold_version and old else set()
    return [(i, bar.model_version, json.dumps(f, sort_keys=True), float(p),
             int(p >= threshold and (i not in old or i in cold_ok)), stamp)
            for i, f, p in zip(ids, feats, probs)]


def score_learned(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], bar: Bar,
                  o: Optional[FitOutcome], skip: AbstractSet[int], now: datetime,
                  factory: Optional[EmbedderFactory], cold_version: Optional[str] = None) -> Optional[int]:
    """Scores the unscored weekly candidates under the learned version; None when the model cannot score.

    A new learned version scores every past weekly candidate too (for the order), but only candidates first
    seen since the last good run may be lifted above the bar by it: an older one is above the learned bar only if
    it was above the cold bar (`cold_version`) as well. So a switch can drop past candidates from triage but
    never sends the whole history to triage at once."""
    rows = [r for r in unscored(conn, bar.model_version) if int(r["cand_id"]) not in skip]
    have, feats = fresh_features(cfg, conn, items, rows, bar, factory)
    if not have:
        return 0
    since = _since_last_run(conn)
    ids = [int(r["cand_id"]) for r in have]
    old = {i for i, r in zip(ids, have) if since is not None and str(r["first_seen"]) < since}
    out = learned_score_rows(conn, bar, o, ids, feats, old, cold_version, now.isoformat())
    if out is None:
        return None
    conn.executemany("INSERT OR REPLACE INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", out)
    conn.commit()
    return len(out)


def learned_step(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                 client: Optional[JsonClient], now: datetime, factory: Optional[EmbedderFactory], cold: Bar,
                 skip: AbstractSet[int], run_id: Optional[str]) -> LearnedStep:
    """Fit, decide, and score under the learned model in use; returns the version the run follows."""
    outcome = fit_and_decide(cfg, conn, items, client, now, factory, cold, RUN, run_id)
    bar = learned_in_use(conn, cfg)
    if bar is None:
        return LearnedStep(cold.model_version, cold_line(cfg, outcome), outcome)
    scored = score_learned(cfg, conn, items, bar, outcome, skip, now, factory, cold.model_version)
    if scored is None:
        note = f"Learned model {bar.model_version} could not score this run (no boosted refit); cold score used"
        return LearnedStep(cold.model_version, cold_line(cfg, outcome), outcome, notes=[note])
    line = _in_use_line(conn, bar)
    if not outcome.active and outcome.fitted:
        line += f" (this week's fit: {'qualifies' if outcome.qualifies else outcome.reason})"
    return LearnedStep(bar.model_version, line, outcome, scored)


def safe_learned_step(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                      client: Optional[JsonClient], now: datetime, factory: Optional[EmbedderFactory], cold: Bar,
                      skip: AbstractSet[int], run_id: Optional[str]) -> LearnedStep:
    """learned_step, falling back to the cold score when it fails, so the weekly run still triages and writes
    its note (the failure is a line in the run's output and footer)."""
    try:
        return learned_step(cfg, conn, items, client, now, factory, cold, skip, run_id)
    except (ValueError, KeyError, TypeError, sqlite3.Error, OSError) as exc:
        logger.warning("learned step failed, cold score used: %s", exc)
        conn.rollback()
        return LearnedStep(cold.model_version, "Score in use: cold (the learned step failed this run)",
                           notes=[f"learned step failed: {exc}; cold score used"])
