"""`discovery fit [--no-enrich]`: a manual fit and its report, and the score
in use for `discovery status`.

It reads the stored labels (it refreshes nothing in Zotero; run `discovery labels sync` first when the inventory
is newer than the newest label), takes the library and discovery locks (stops at once when it is held), and fits as kind
`manual`, which reports but never counts toward the switch. Below 100 positives or 100 negatives by weight, or
with `--no-enrich`, it is a preview from 20 of each and writes nothing. Below 20 of either it prints the label
counts and stores nothing.
"""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO

from ...config import Config
from ...console import alert, say
from ...lock import BOTH, LockHeld, locks
from ...exit_codes import EXIT_LOCK
from ...net.http import JsonClient
from ...related.embeddings import EmbedderFactory
from ..bars import Bar, current_bar, learned_in_use
from ..cuts import CENTERED
from ..store import open_store, store_path
from .decide import MANUAL, RUN_MIN, FitOutcome, eligibility, fit_and_decide
from .result import ModelResult, coefficients



def label_lines(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute("SELECT label, source, COUNT(*), SUM(weight) FROM labels GROUP BY label, source "
                        "ORDER BY label DESC, source").fetchall()
    if not rows:
        return ["Labels: none"]
    parts = [f"{r[0]} {r[1]} {r[2]} (weight {float(r[3] or 0):g})" for r in rows]
    return ["Labels: " + ", ".join(parts)]


def stale_labels_note(conn: sqlite3.Connection, inventory: Path) -> Optional[str]:
    """A note when the inventory was written after the newest label (labels sync has not seen it)."""
    row = conn.execute("SELECT MAX(time) FROM labels").fetchone()
    if row is None or row[0] is None or not inventory.exists():
        return None
    try:
        newest = datetime.fromisoformat(str(row[0]))
    except ValueError:
        return None
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    written = datetime.fromtimestamp(inventory.stat().st_mtime, tz=timezone.utc)
    if written <= newest:
        return None
    return "The Zotero inventory is newer than the newest label: run `zotwise discovery labels sync` first"


def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{round(100 * value)} percent"


def _num(value: Optional[float], places: int = 2) -> str:
    return "-" if value is None else f"{value:.{places}f}"


def _model_line(r: ModelResult, kept: int, n: int, label: str) -> str:
    return (f"{label}: log loss {r.log_loss:.3f}, recall {r.recall:.2f} at {r.bar:.2f}, keeps {kept:,} of {n:,}")


def report_lines(o: FitOutcome, cfg: Config, in_use: str) -> List[str]:
    """The manual fit's report (`o` is fitted)."""
    assert o.result is not None and o.training is not None
    p, s = o.result.primary, o.result.shadow
    preview = not o.eligibility.ok(RUN_MIN)
    why = (" (preview: below 100 positive and 100 negative by weight)" if preview
           else " (preview: --no-enrich)" if o.preview else "")
    lines = [f"Fit {o.fit_id}{why}",
             f"Training rows: {o.training.n} labelled candidates with vectors ({o.eligibility.line()}); "
             f"left out without a vector {o.training.not_embedded}",
             f"Unknown cites: {o.training.n_unknown_cites} labelled candidates"]
    e = o.training.enrich
    lines.append("Enrichment skipped (--no-enrich)" if e is None else
                 f"Enriched {e.enriched} of {e.due} labelled candidates ({e.requests} requests)"
                 + (f"; stopped: {e.stopped}" if e.stopped else ""))
    params = p.params or s.params
    lines += [f"Chosen C: {_num(params['c'] if params else None, 4)}; bar {p.bar:.4f}",
              f"Out-of-fold recall at the bar: {p.recall:.3f} overall, {_num(p.recall_title_only, 3)} title only",
              f"Last week's candidates ({o.week.n} from {o.week.run_id or 'no good run yet'}): above the bar learned "
              f"{_pct(o.share_learned)}, cold {_pct(o.share_cold)}"]
    if params:
        lines.append("Coefficients (standardised): " + ", ".join(f"{k} {v:+.3f}" for k, v in coefficients(params)))
    by_kind = {p.kind: (p, o.kept), s.kind: (s, o.kept_shadow)}
    left = _model_line(by_kind["logistic"][0], by_kind["logistic"][1], o.week.n,
                       "logistic" + ("" if p.kind == "logistic" else " (shadow)"))
    right = _model_line(by_kind["boosted"][0], by_kind["boosted"][1], o.week.n,
                        "boosted" + (" (shadow)" if p.kind == "logistic" else ""))
    lines.append(f"{left} | {right}")
    if o.qualifies:
        lines.append("A run fit like it would qualify" + (" (once there are 100 and 100 by weight)" if preview else ""))
    else:
        lines.append(f"A run fit like it would not qualify: {o.reason}")
    if preview:
        lines.append(f"A run fit {o.eligibility.missing(RUN_MIN)}")
    if o.preview:
        lines.append("Not stored: a preview writes nothing")
    lines.append(f"Score in use: {in_use}")
    return lines


def in_use_text(conn: Optional[sqlite3.Connection], cfg: Config) -> str:
    bar = learned_in_use(conn, cfg)
    if bar is not None:
        return f"{bar.model_version} (learned)"
    cold = current_bar(conn, CENTERED in cfg.discovery_cuts)
    off = "; discovery_learned is off" if cfg.discovery_learned == "off" else ""
    return f"cold{'' if cold is None else ' ' + cold.model_version}{off}"


def status_lines(conn: Optional[sqlite3.Connection], cfg: Config) -> List[str]:
    """`discovery status`: the score in use and the newest fit in one line."""
    if conn is None:
        return ["Score in use: cold (no store yet)"]
    lines = [f"Score in use: {in_use_text(conn, cfg)}"]
    try:
        row = conn.execute("SELECT * FROM fits ORDER BY fitted_at DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        row = None     # a store from before the fits table, opened read-only
    if row is None:
        return lines + ["Newest fit: none"]
    state = "qualifies" if row["qualifies"] else f"does not qualify: {row['reason']}"
    lines.append(f"Newest fit: {row['fit_id']} ({row['kind']}, {str(row['fitted_at'])[:10]}): "
                 f"{float(row['pos_weight']):g} positive, {float(row['neg_weight']):g} negative by weight; recall "
                 f"{_num(row['oof_recall'])} at {_num(row['bar'], 4)}; last week above the bar learned "
                 f"{_pct(row['share_learned'])}, cold {_pct(row['share_cold'])}; {state}")
    return lines


def fit_command(cfg: Config, items: Sequence[Dict[str, Any]], client: Optional[JsonClient], run_id: str,
                out: Optional[TextIO], factory: Optional[EmbedderFactory] = None,
                now: Optional[datetime] = None) -> int:
    try:
        with locks(cfg.data_dir, BOTH, f"discovery fit {run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                return _fit(cfg, conn, items, client, out, factory, now or datetime.now(timezone.utc))
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def _fit(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], client: Optional[JsonClient],
         out: Optional[TextIO], factory: Optional[EmbedderFactory], now: datetime) -> int:
    say("discovery fit" + (" (no enrichment)" if client is None else ""), out)
    note = stale_labels_note(conn, cfg.zotero_out_dir / "inventory.json")
    if note:
        say(note, out)
    for line in label_lines(conn):
        say(line, out)
    base: Optional[Bar] = current_bar(conn, CENTERED in cfg.discovery_cuts)
    if base is None:
        alert("no cold bar yet: run `zotwise discovery score` first", out)
        return 1
    o = fit_and_decide(cfg, conn, items, client, now, factory, base, MANUAL)
    if not o.fitted:
        e = eligibility(conn)
        say(f"No fit: {o.error} ({e.line()}; a preview needs 20 of each, a run fit 100)", out)
        say(f"Score in use: {in_use_text(conn, cfg)}", out)
        return 0
    for line in report_lines(o, cfg, in_use_text(conn, cfg)):
        say(line, out)
    return 0
