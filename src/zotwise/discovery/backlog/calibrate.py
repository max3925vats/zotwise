"""The backlog calibration note, built but not blocking triage.

`discovery backlog calibrate` draws 100 backlog-only candidates scored under the current model version, spread
over the score range: ten score deciles, ten from each, with a fixed seed stored in `backlog_state`. A second call
does not draw again (it writes the note again only if the file is gone). Each candidate is a title, venue, year
and its DOI link or alert URL, then three boxes, one per line, as the trial note has them:
`- [ ] close <!-- cand_id: N -->`, then adjacent, then not. The note is
`<vault_root>/<discovery_dir>/Backlog/Calibration YYYY-MM-DD.md`.

`discovery labels sync` reads the newest calibration note: `close` or `adjacent` ticked is a positive and `not` a
negative, both weight 1, source `tick`; a paper ticked more than once is skipped and reported. A tick never takes
back a positive; a later save turns a tick negative positive (labels.py).
"""

import os
import random
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ...config import Config
from ..hub_notes import BACKLOG_FOLDER, CALIBRATION_PREFIX as NOTE_PREFIX
from ..labels import NEG, POS, TICK
from ..store import alert_backlog_only
from ..triage.trial_note import read_ticks
from .windows import set_state, state

STATE_KEY = "calibration"
PER_DECILE, DECILES = 10, 10
TICK_WEIGHT = 1.0
_DATED = re.compile(r"^Calibration (\d{4}-\d{2}-\d{2})\.md$")


def backlog_folder(cfg: Config) -> Path:
    return cfg.vault_root / cfg.discovery_dir / BACKLOG_FOLDER


def _version(conn: sqlite3.Connection) -> Optional[str]:
    # The cold bar only: backlog and backfill keep the cold score, a learned row never counts.
    row = conn.execute("SELECT model_version FROM bars WHERE kind = 'cold' ORDER BY computed_at DESC LIMIT 1").fetchone()
    return str(row[0]) if row else None


def draw(conn: sqlite3.Connection, version: str, seed: int) -> List[int]:
    """Ten from each score decile of the scored backlog-only candidates not in the library (fewer when a decile is
    short), in score order."""
    ours = alert_backlog_only(conn)
    rows = [r for r in conn.execute(
        "SELECT s.cand_id, s.score FROM scores s JOIN candidates c USING (cand_id) WHERE s.model_version = ? "
        "AND c.in_library = 0 ORDER BY s.score DESC, s.cand_id", (version,)) if int(r[0]) in ours]
    if not rows:
        return []
    rng = random.Random(seed)
    picked: List[int] = []
    n = len(rows)
    for d in range(DECILES):
        band = [int(r[0]) for r in rows[d * n // DECILES:(d + 1) * n // DECILES]]
        picked += rng.sample(band, min(PER_DECILE, len(band)))
    order = {int(r[0]): i for i, r in enumerate(rows)}
    return sorted(picked, key=order.__getitem__)


def _link(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    if row["doi"]:
        return f"https://doi.org/{row['doi']}"
    url = conn.execute("SELECT resolved_url FROM alert_listings WHERE cand_id = ? AND resolved_url IS NOT NULL "
                       "LIMIT 1", (row["cand_id"],)).fetchone()
    return f"{url[0]} (No DOI found; from the alert.)" if url else "No DOI found."


def note_text(conn: sqlite3.Connection, ids: Sequence[int], day: str, seed: int) -> str:
    lines = ["---", "type: discovery-backlog-calibration", f"date: {day}", f"seed: {seed}", "---", "",
             f"# Backlog calibration {day}", "",
             "Tick one box per paper: close, adjacent or not. `discovery labels sync` reads them as labels "
             "(close and adjacent positive, not negative). Untick to leave a paper out.", ""]
    for i, cid in enumerate(ids, 1):
        row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
        if row is None:
            continue
        title = " ".join((row["title"] or "").split())
        meta = ", ".join(str(x) for x in (row["venue"], row["year"]) if x)
        lines += [f"{i}. **{title}**" + (f" ({meta})" if meta else ""), f"   {_link(conn, row)}"]
        lines += [f"   - [ ] {kind} <!-- cand_id: {cid} -->" for kind in ("close", "adjacent", "not")]
        lines.append("")
    return "\n".join(lines)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class CalibrateResult:
    path: Optional[Path]
    drawn_now: bool
    count: int
    message: str = ""


def calibrate(conn: sqlite3.Connection, cfg: Config, now: datetime) -> CalibrateResult:
    stored = state(conn, STATE_KEY)
    folder = backlog_folder(cfg)
    if stored:
        path = folder / stored["file"]
        if not path.exists():
            _write(path, note_text(conn, stored["ids"], stored["date"], stored["seed"]))
            return CalibrateResult(path, False, len(stored["ids"]), "drawn before; the note was missing and is "
                                                                    "written again")
        return CalibrateResult(path, False, len(stored["ids"]), "drawn before; nothing drawn again")
    version = _version(conn)
    if version is None:
        return CalibrateResult(None, False, 0, "no scores yet: run `discovery backlog rank` first")
    day = now.astimezone().date().isoformat()
    seed = int(now.timestamp())
    ids = draw(conn, version, seed)
    if not ids:
        return CalibrateResult(None, False, 0, "no scored backlog candidates yet: run `discovery backlog rank` first")
    name = f"{NOTE_PREFIX}{day}.md"
    _write(folder / name, note_text(conn, ids, day, seed))
    set_state(conn, STATE_KEY, {"ids": ids, "seed": seed, "date": day, "file": name, "model_version": version})
    return CalibrateResult(folder / name, True, len(ids))


def newest_note(cfg: Config) -> Optional[Path]:
    folder = backlog_folder(cfg)
    if not folder.is_dir():
        return None
    dated = [(m.group(1), p) for p in folder.iterdir() if (m := _DATED.match(p.name))]
    return max(dated)[1] if dated else None


@dataclass
class TickLabels:
    note: Optional[str] = None
    positive: int = 0
    negative: int = 0
    kept: int = 0                     # a positive already there: never taken back by a tick
    doubled: List[int] = field(default_factory=list)

    def lines(self) -> List[str]:
        if self.note is None:
            return []
        out = [f"Calibration ticks ({self.note}): positive {self.positive}, negative {self.negative}, positives kept "
               f"{self.kept}"]
        if self.doubled:
            out.append(f"  ticked more than once, skipped: {len(self.doubled)} ({', '.join(map(str, self.doubled))})")
        return out


def tick_labels(conn: sqlite3.Connection, cfg: Config, now: datetime) -> TickLabels:
    """Labels from the newest calibration note (module docstring)."""
    path = newest_note(cfg)
    result = TickLabels()
    if path is None:
        return result
    result.note = path.name
    calls, result.doubled = read_ticks(path.read_text(encoding="utf-8"))
    have: Dict[int, Tuple[str, str]] = {int(r[0]): (r[1], r[2]) for r in
                                        conn.execute("SELECT cand_id, label, source FROM labels")}
    stamp = now.isoformat()
    for cid, call in sorted(calls.items()):
        label = POS if call in ("close", "adjacent") else NEG
        if have.get(cid, ("", ""))[0] == POS:
            result.kept += 1
            continue
        conn.execute("INSERT OR REPLACE INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,?)",
                     (cid, label, TICK_WEIGHT, TICK, stamp))
        if label == POS:
            result.positive += 1
        else:
            result.negative += 1
    conn.commit()
    return result


__all__ = ["CalibrateResult", "TickLabels", "backlog_folder", "calibrate", "draw", "newest_note", "note_text",
           "tick_labels"]
