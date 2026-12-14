"""`discovery note [--dry-run]`: the weekly note written from the verdicts already in the store, at any time.

The hand flow is `discovery run --collect-only`, then `discovery triage` (any route), then this. It lists the read
papers not yet listed in an earlier weekly note, laid out as a run's note (note.py), under the discovery lock,
with no network and no model. When today already has a weekly note, that note is rewritten in place
(note_refresh.py keeps its ticks and marks); otherwise a new `YYYY-MM-DD Discovery.md` is written. With nothing
new to list nothing is written. The footer and the dates come from the newest `discovery run`.
"""

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Optional, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..lock import DISCOVERY, run_locked
from .adds.ticks import WEEKLY_NOTE
from .note import TOP_NOT, TITLES, gather, write_note
from .store import open_store, open_store_readonly, store_path

NOTHING = "discovery note: no read papers to list that an earlier weekly note has not listed; nothing written"


def today_note(folder: Path, day: date) -> Optional[Path]:
    """Today's newest weekly note, the one a refresh rewrites; None when today has none."""
    if not folder.is_dir():
        return None
    found = [p for p in folder.iterdir() if p.is_file() and WEEKLY_NOTE.match(p.name)
             and p.name.startswith(f"{day.isoformat()} Discovery")]
    number = lambda p: int(p.stem.rsplit(" ", 1)[1]) if p.stem.rsplit(" ", 1)[1].isdigit() else 1  # noqa: E731
    return max(found, key=number) if found else None


def last_run(conn: sqlite3.Connection) -> Tuple[Dict[str, Any], int]:
    """The newest `discovery run`'s counts (window and feeds for the footer) and the papers triaged since it
    started."""
    row = conn.execute("SELECT start, counts FROM runs WHERE kind = 'run' ORDER BY start DESC LIMIT 1").fetchone()
    if row is None:
        return {}, 0
    counts = json.loads(row["counts"]) if row["counts"] else {}
    try:
        triaged = conn.execute("SELECT COUNT(DISTINCT cand_id) FROM triage WHERE julianday(time) >= julianday(?)",
                               (row["start"],)).fetchone()[0]
    except sqlite3.OperationalError:      # no triage yet
        triaged = 0
    return counts, int(triaged)


def _new_items(conn: sqlite3.Connection, cfg: Config, rel: Optional[str]) -> Dict[str, list]:
    """Section -> the items not yet listed in any weekly note (a refresh's own items left out)."""
    counts, _ = last_run(conn)
    sections = gather(conn, counts.get("model_version"), 0, rel)
    if rel is None:
        return sections
    mine = {int(r[0]) for r in conn.execute("SELECT cand_id FROM shown WHERE note_file = ?", (rel,))}
    return {s: [i for i in items if i.cand_id not in mine] for s, items in sections.items()}


def _rel(cfg: Config, path: Optional[Path]) -> Optional[str]:
    return str(PurePosixPath(cfg.discovery_dir) / path.name) if path is not None else None


def _count_line(sections: Dict[str, list]) -> str:
    return ", ".join(f"{TITLES[s].split(' (')[0].lower()} {len(sections.get(s, ()))}" for s in TITLES)


def dry_run(cfg: Config, out: Optional[TextIO]) -> int:
    """What the note would list, from the store opened read-only; writes nothing."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        say("discovery note: no discovery store yet; nothing to write", out)
        return 0
    try:
        day = datetime.now().astimezone().date()
        target = today_note(cfg.vault_root / cfg.discovery_dir, day)
        try:
            new = _new_items(conn, cfg, _rel(cfg, target))
        except sqlite3.OperationalError:          # triage has never run on this store
            new = {}
        if not any(v for s, v in new.items() if s != TOP_NOT):
            say(NOTHING.replace("nothing written", "nothing would be written"), out)
            return 0
        where = f"rewrite {_rel(cfg, target)}" if target else f"write {cfg.discovery_dir}/{day.isoformat()} Discovery.md"
        say(f"discovery note --dry-run: would {where}, new: {_count_line(new)}", out)
        for section in TITLES:
            for item in new.get(section, ()):
                say(f"  {TITLES[section]}: {item.title}", out)
        return 0
    finally:
        conn.close()


def _write(cfg: Config, run_id: str, out: Optional[TextIO]) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        day = datetime.now().astimezone().date()
        target = today_note(cfg.vault_root / cfg.discovery_dir, day)
        try:
            new = _new_items(conn, cfg, _rel(cfg, target))
        except sqlite3.OperationalError:
            new = {}
        if not any(v for s, v in new.items() if s != TOP_NOT):
            say(NOTHING, out)
            return 0
        counts, triaged = last_run(conn)
        note = write_note(cfg, conn, run_id, day, counts, triaged, target)
        c = note.counts
        say(f"Note: {note.rel} ({'rewritten' if target else 'new'}): read {c['read']}, preprints {c['preprint']}, "
            f"could not triage {c['could_not_triage']}", out)
        return 0
    finally:
        conn.close()


def note_command(cfg: Config, dry: bool, run_id: str, out: Optional[TextIO]) -> int:
    """`discovery note`: the dry run takes no lock; the real one stops at once on a held discovery lock."""
    if dry:
        return dry_run(cfg, out)
    return run_locked(cfg.data_dir, (DISCOVERY,), f"discovery note {run_id}", lambda: _write(cfg, run_id, out),
                      lambda m: alert(m, out))


__all__ = ["note_command", "today_note"]
