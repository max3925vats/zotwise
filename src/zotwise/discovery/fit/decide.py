"""When the learned fit runs, whether it qualifies, and when it becomes the score in use.

- A run fit (kind `run`) needs 100 positives and 100 negatives counted by weight (a calibration tick weighs 1,
  an unsaved negative 0.5); `discovery fit` (kind `manual`) previews from 20 of each and never counts. A
  preview (below the run line, or without enrichment) writes nothing: no `fits` row and no learned bar, so a
  look at the labels never leaves a bar behind.
- Every stored fit has its own id: a rerun on the same day with the same labels gets a numbered one, so its
  row never replaces another fit's, the one in use above all.
- A run fit qualifies when its out-of-fold recall is at least 0.95, its share of last week's candidates above
  its bar is below the cold share, and that share is within a factor of two of the previous run fit's (no check
  without one, or when the previous share was 0).
- The second qualifying run fit in a row becomes the score in use (`active_from`); once one is in use, each
  qualifying run fit replaces it and a non-qualifying one leaves it. With `discovery_learned = "off"` fits are
  stored and reported and nothing becomes active. Streaks and the in-use model are per model kind.
"""

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional, Sequence, Tuple

from ...config import Config
from ...net.http import JsonClient
from ...related.embeddings import EmbedderFactory
from ..bars import Bar, insert_learned, learned_in_use
from .data import TrainingSet, build_training, label_counts
from .result import RECALL_TARGET, FitError, FitResult, ModelResult, fit_id
from .week import Week, last_week

logger = logging.getLogger(__name__)

RUN, MANUAL = "run", "manual"
RUN_MIN, PREVIEW_MIN = 100.0, 20.0
SHARE_FACTOR = 2.0


@dataclass(frozen=True)
class Eligibility:
    pos_weight: float
    neg_weight: float
    n_pos: int
    n_neg: int

    def ok(self, minimum: float) -> bool:
        return self.pos_weight >= minimum and self.neg_weight >= minimum

    def missing(self, minimum: float) -> str:
        """`needs 35.5 more negative` and the like; empty when nothing is missing."""
        parts = [f"{minimum - w:g} more {name}" for name, w in (("positive", self.pos_weight),
                                                                 ("negative", self.neg_weight)) if w < minimum]
        return "needs " + " and ".join(parts) if parts else ""

    def line(self) -> str:
        return f"{self.pos_weight:g} positive, {self.neg_weight:g} negative by weight"


def eligibility(conn: sqlite3.Connection) -> Eligibility:
    return Eligibility(*label_counts(conn))


def qualify(result: ModelResult, share_learned: Optional[float], share_cold: Optional[float],
            previous: Optional[float]) -> Tuple[bool, Optional[str]]:
    """(qualifies, why not in one line)."""
    if result.recall < RECALL_TARGET:
        return False, f"out-of-fold recall {result.recall:.3f} is below {RECALL_TARGET}"
    if share_learned is None or share_cold is None:
        return False, "no candidates from last week to compare the bars on"
    if share_learned >= share_cold:
        return False, f"share above its bar {share_learned:.3f} is not below the cold share {share_cold:.3f}"
    if previous is not None and previous > 0:
        if share_learned > SHARE_FACTOR * previous:
            return False, f"share above its bar {share_learned:.3f} more than doubled from {previous:.3f}"
        if share_learned < previous / SHARE_FACTOR:
            return False, f"share above its bar {share_learned:.3f} more than halved from {previous:.3f}"
    return True, None


def previous_run_fit(conn: sqlite3.Connection, model_kind: str, before: str, not_id: str,
                     week_run_id: Optional[str] = None) -> Optional[sqlite3.Row]:
    """The newest run fit of this model kind before `before` from another week (manual fits never count). A
    rerun of the same week (the same `last week`) is not the previous weekly fit: two fits in a row means two
    weeks."""
    return conn.execute("SELECT * FROM fits WHERE kind = ? AND model_kind = ? AND fitted_at <= ? AND fit_id != ? "
                        "AND week_run_id IS NOT ? ORDER BY fitted_at DESC LIMIT 1",
                        (RUN, model_kind, before, not_id, week_run_id)).fetchone()


def becomes_active(conn: sqlite3.Connection, cfg: Config, kind: str, qualifies: bool,
                   previous: Optional[sqlite3.Row]) -> bool:
    if kind != RUN or not qualifies or cfg.discovery_learned == "off":
        return False
    if learned_in_use(conn, cfg) is not None:
        return True        # each qualifying run fit replaces the one in use
    return previous is not None and bool(previous["qualifies"])


@dataclass
class FitOutcome:
    kind: str
    eligibility: Eligibility
    minimum: float
    fit_id: Optional[str] = None
    result: Optional[FitResult] = None
    training: Optional[TrainingSet] = None
    week: Week = field(default_factory=Week)
    share_learned: Optional[float] = None
    share_shadow: Optional[float] = None
    kept: int = 0
    kept_shadow: int = 0
    qualifies: bool = False
    reason: Optional[str] = None
    active: bool = False
    error: Optional[str] = None
    bar: Optional[Bar] = None        # the learned bar row of this fit
    preview: bool = False            # a manual fit that writes nothing

    @property
    def fitted(self) -> bool:
        return self.result is not None

    @property
    def share_cold(self) -> Optional[float]:
        return self.week.share(self.week.cold_above)


def _kept(result: ModelResult, week: Week) -> int:
    if not week.n:
        return 0
    return int((result.predict(week.X) >= result.bar).sum())


def _shadow_json(out: FitOutcome) -> str:
    assert out.result is not None
    numbers: Dict[str, Any] = {**out.result.shadow.numbers(), "week_kept": out.kept_shadow,
                               "share": None if out.share_shadow is None else round(out.share_shadow, 6)}
    return json.dumps(numbers, sort_keys=True)


def is_preview(kind: str, elig: Eligibility, enriched: bool) -> bool:
    """A manual fit below the run line, or without enrichment (its features differ from a real fit's), only
    reports."""
    return kind == MANUAL and (not enriched or not elig.ok(RUN_MIN))


def _own_id(conn: sqlite3.Connection, wanted: str) -> str:
    """`wanted`, or `wanted-2`, `-3` and so on when a fit or a bar already has it: the same day and labels give
    the same hash, and a replaced row would drop the fit in use and its bar."""
    taken = {str(r[0]) for r in conn.execute(
        "SELECT fit_id FROM fits WHERE fit_id = ? OR fit_id LIKE ? UNION "
        "SELECT model_version FROM bars WHERE model_version = ? OR model_version LIKE ?",
        (wanted, wanted + "-%", wanted, wanted + "-%"))}
    n, candidate = 1, wanted
    while candidate in taken:
        n += 1
        candidate = f"{wanted}-{n}"
    return candidate


def _store(conn: sqlite3.Connection, out: FitOutcome, base: Bar, run_id: Optional[str], now: datetime) -> None:
    assert out.result is not None and out.training is not None and out.fit_id is not None
    p = out.result.primary
    params = out.result.primary.params if p.params is not None else out.result.shadow.params
    pos_w, neg_w = out.training.weights()
    stamp = now.isoformat()
    conn.execute(
        "INSERT INTO fits (fit_id, kind, run_id, base_version, fitted_at, pos_weight, neg_weight, n_pos, "
        "n_neg, n_unknown_cites, features, c, model, model_kind, bar, oof_recall, oof_recall_title_only, "
        "oof_log_loss, week_run_id, week_candidates, share_learned, share_cold, week_kept, shadow, qualifies, "
        "reason, active_from) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (out.fit_id, out.kind, run_id, base.model_version, stamp, pos_w, neg_w, int((out.training.y == 1).sum()),
         int((out.training.y == 0).sum()), out.training.n_unknown_cites,
         json.dumps(params["features"] if params else []), None if params is None else params["c"],
         json.dumps(params, sort_keys=True) if params else None, p.kind, p.bar, p.recall, p.recall_title_only,
         p.log_loss, out.week.run_id, out.week.n, out.share_learned, out.share_cold, out.kept, _shadow_json(out),
         int(out.qualifies), out.reason, stamp if out.active else None))
    conn.commit()


def fit_and_decide(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], client: Optional[JsonClient],
                   now: datetime, factory: Optional[EmbedderFactory], base: Bar, kind: str = RUN,
                   run_id: Optional[str] = None) -> FitOutcome:
    """Fits when the labels allow, stores the fit (its `fits` row and learned bar) and decides whether it becomes
    the score in use. Below the minimum nothing is fitted or stored; the outcome says what is missing. A preview
    is fitted and reported but not stored."""
    elig = eligibility(conn)
    minimum = RUN_MIN if kind == RUN else PREVIEW_MIN
    out = FitOutcome(kind, elig, minimum)
    if not elig.ok(minimum):
        out.error = elig.missing(minimum)
        return out
    ts = build_training(cfg, conn, items, client, now, factory, base)
    out.training = ts
    from .model import fit_models    # scikit-learn loads only when a fit is made
    try:
        out.result = fit_models(ts, cfg.discovery_learned_model)
    except FitError as exc:
        out.error = str(exc)
        return out
    p = out.result.primary
    # A manual fit has its own id, so it never replaces the run fit of the same day and labels.
    out.preview = is_preview(kind, elig, client is not None)
    wanted = fit_id(now.date(), ts, base.model_version, p.kind) + ("-m" if kind == MANUAL else "")
    out.fit_id = wanted if out.preview else _own_id(conn, wanted)
    out.week = last_week(cfg, conn, items, base, factory)
    out.kept, out.kept_shadow = _kept(p, out.week), _kept(out.result.shadow, out.week)
    out.share_learned, out.share_shadow = out.week.share(out.kept), out.week.share(out.kept_shadow)
    previous = previous_run_fit(conn, p.kind, now.isoformat(), out.fit_id, out.week.run_id)
    prev_share = None if previous is None or previous["share_learned"] is None else float(previous["share_learned"])
    out.qualifies, out.reason = qualify(p, out.share_learned, out.share_cold, prev_share)
    out.active = becomes_active(conn, cfg, kind, out.qualifies, previous)
    if kind == RUN and not out.qualifies and learned_in_use(conn, cfg) is not None:
        out.reason = f"{out.reason}; the previous learned model stays in use"
    if out.preview:
        return out
    out.bar = insert_learned(conn, out.fit_id, p.bar, base, now)
    _store(conn, out, base, run_id, now)
    return out
