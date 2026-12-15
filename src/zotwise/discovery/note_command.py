"""`discovery note [--dry-run]`: the weekly note written from the verdicts already in the store, at any time.

The hand flow is `discovery run --collect-only`, then `discovery triage` (any route), then this. It lists the read
papers not yet listed in an earlier weekly note, laid out as a run's note (note.py), under the discovery lock,
with no network and no model. When today already has a weekly note, that note is rewritten in place
(note_refresh.py keeps its ticks and marks); otherwise a new `YYYY-MM-DD Discovery.md` is written. With nothing
new to list nothing is written.

The papers listed may have been collected and triaged long after the newest `discovery run`, so the footer and the
dates describe them, not that run: per feed how many listed papers it found, how many are scored and above the
bar, the days they were first found, and the score version they are shown under (the bar in use, as triage uses
it). The note is recorded as the newest `discovery run`'s note (its counts' `note`, with `by_hand` set), so the
status screens name it; the rest of that run's record is kept.
"""

import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Mapping, Optional, Sequence, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..lock import DISCOVERY, run_locked
from .adds.ticks import WEEKLY_NOTE
from .bars import active_model
from .feeds import BUILT
from .note import LISTED_KEY, TOP_NOT, TITLES, Item, NoteResult, gather, write_note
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


def _version(conn: sqlite3.Connection, cfg: Config) -> Optional[str]:
    """The score version the listed papers are shown under: the bar in use; None before any bar."""
    bar = active_model(conn, cfg)
    return bar.model_version if bar is not None else None


def listed_counts(conn: sqlite3.Connection, sections: Mapping[str, Sequence[Item]],
                  version: Optional[str]) -> Tuple[Dict[str, Any], int]:
    """The footer's counts for the papers listed (Could not triage included, the passed-over callout left out),
    and how many of them have a verdict."""
    items = [i for s, v in sections.items() if s != TOP_NOT for i in v]
    ids = [i.cand_id for i in items]
    marks = ",".join("?" * len(ids))
    seen = [str(r[0])[:10] for r in conn.execute(
        f"SELECT first_seen FROM candidates WHERE cand_id IN ({marks}) AND first_seen IS NOT NULL", ids)]
    above: Optional[int] = None
    if version is not None:
        above = int(conn.execute(f"SELECT COUNT(*) FROM scores WHERE model_version = ? AND above_bar = 1 "
                                 f"AND cand_id IN ({marks})", [version, *ids]).fetchone()[0])
    feeds = Counter(f for i in items for f in i.feeds)
    order = [f for f in BUILT if f in feeds] + sorted(set(feeds) - set(BUILT))
    counts = {"window": [min(seen), max(seen)] if seen else ["?", "?"],
              "feeds": {f: {"items": feeds[f]} for f in order},
              "scored": sum(1 for i in items if i.score is not None), "total": {"above_bar": above},
              "model_version": version, LISTED_KEY: {"version": version}}
    return counts, sum(1 for i in items if i.verdict is not None)


def record_on_newest_run(conn: sqlite3.Connection, note: NoteResult) -> Optional[str]:
    """Records the note as the newest `discovery run`'s note; returns that run's id, or None with no run."""
    row = conn.execute("SELECT run_id, counts FROM runs WHERE kind = 'run' ORDER BY start DESC LIMIT 1").fetchone()
    if row is None:
        return None
    counts = json.loads(row["counts"]) if row["counts"] else {}
    counts["note"] = {"file": note.rel, "name": note.name, **note.counts,
                      "by_hand": datetime.now(timezone.utc).isoformat()}
    conn.execute("UPDATE runs SET counts = ? WHERE run_id = ?", (json.dumps(counts), row["run_id"]))
    conn.commit()
    return str(row["run_id"])


def _new_items(conn: sqlite3.Connection, cfg: Config, rel: Optional[str]) -> Dict[str, list]:
    """Section -> the items not yet listed in any weekly note (a refresh's own items left out)."""
    sections = gather(conn, _version(conn, cfg), 0, rel)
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
    path = store_path(cfg.data_dir)
    if not path.exists():
        # Nothing to list, and opening would create an empty store.
        say("discovery note: no discovery store yet; nothing written", out)
        return 0
    conn = open_store(path)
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
        version = _version(conn, cfg)
        note = write_note(cfg, conn, run_id, day, {"model_version": version}, 0, target,
                          describe=lambda sections: listed_counts(conn, sections, version))
        c = note.counts
        say(f"Note: {note.rel} ({'rewritten' if target else 'new'}): read {c['read']}, preprints {c['preprint']}, "
            f"could not triage {c['could_not_triage']}", out)
        run = record_on_newest_run(conn, note)
        say(f"Recorded as the note of {run}." if run else
            "No discovery run to record it on yet: the status screens will not name it.", out)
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
