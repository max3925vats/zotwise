"""Superseded JSONs a stopped rerun left aside, put back.

The pool once put a rerun's JSON back only when its session finished, so a Ctrl-C or SIGTERM left it in
out/<version>/_superseded/ with none in out/<version>/; SIGKILL still can, on either path. Such a paper counts as not
extracted: its note drops out at the next render and `rerun --extracted-with` no longer selects it.

An orphan is a key with a JSON in _superseded/ and none beside it, and no `extractions` row recording an ok
extraction after the superseded file's time. That time is the file's ctime: `set_aside` is a rename, which sets ctime
to the moment the JSON was moved aside, while mtime keeps the time the old JSON was written. The newest such file goes
back. Two cases the rule would get wrong are listed instead of moved: a newer JSON of that key in _invalid/ (a JSON
kept after the rerun, then found invalid; which one is the paper's is not for this step to judge), and a
model_mismatch row after it (a mismatched JSON kept on purpose, that has since gone).
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import state as st
from .extract import MODEL_MISMATCH, OK

logger = logging.getLogger(__name__)

SUPERSEDED = "_superseded"
INVALID = "_invalid"


@dataclass(frozen=True)
class Orphan:
    item_key: str
    version: str
    path: Path                      # the newest superseded JSON of the key
    held: Optional[str] = None      # why it is listed instead of moved; None: it goes back


def _ctime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_ctime, tz=timezone.utc)


def _parse(stamp: Optional[str]) -> Optional[datetime]:
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _later_outcomes(conn: Optional[sqlite3.Connection], key: str, after: datetime) -> List[str]:
    """Outcomes of this key's extractions recorded after `after`, any skill version. `extracted_at` is in whole
    seconds and `after` (a ctime) is not, so both are compared at one-second resolution and the same second counts
    as later: a rerun that started in the second its JSON went aside is after it."""
    if conn is None:
        return []
    second = after.replace(microsecond=0)
    rows = conn.execute("SELECT outcome, extracted_at FROM extractions WHERE item_key = ?", (key,)).fetchall()
    return [r[0] for r in rows if (t := _parse(r[1])) is not None and t.replace(microsecond=0) >= second]


def _by_key(folder: Path) -> Dict[str, List[Path]]:
    """<key>.<suffix>.json files grouped by key (Zotero keys carry no dot)."""
    grouped: Dict[str, List[Path]] = {}
    if folder.is_dir():
        for path in folder.glob("*.json"):
            grouped.setdefault(path.name.split(".", 1)[0], []).append(path)
    return grouped


def find(out_dir: Path, conn: Optional[sqlite3.Connection]) -> List[Orphan]:
    """Every orphaned superseded JSON under out/<version>/, read only."""
    found: List[Orphan] = []
    if not out_dir.is_dir():
        return found
    for vdir in sorted(p for p in out_dir.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
        invalid = _by_key(vdir / INVALID)
        for key, paths in sorted(_by_key(vdir / SUPERSEDED).items()):
            if (vdir / f"{key}.json").exists():
                continue
            newest = max(paths, key=lambda p: p.stat().st_ctime)
            aside = _ctime(newest)
            later = _later_outcomes(conn, key, aside)
            if OK in later:
                continue                # extracted again since; that JSON's whereabouts are not this step's
            held = None
            if any(_ctime(p) > aside for p in invalid.get(key, [])):
                held = f"a newer JSON of {key} is in {INVALID}/"
            elif MODEL_MISMATCH in later:
                held = "a model-mismatch extraction was recorded after it"
            found.append(Orphan(key, vdir.name, newest, held))
    return found


def lines(found: List[Orphan], moved: bool) -> List[str]:
    """One line per paper: put back (or, read only, to be put back), or left where it is and why."""
    verb = "put back" if moved else "would be put back at the next ingest run"
    out = []
    for o in found:
        where = f"{o.version}/{SUPERSEDED}/{o.path.name}"
        if o.held is None:
            out.append(f"{o.item_key}: rerun JSON left aside by a stopped run, {verb} ({where})")
        else:
            out.append(f"{o.item_key}: rerun JSON left aside ({where}), not moved: {o.held}; check by hand")
    return out


def repair(out_dir: Path, state_path: Path, dry_run: bool) -> List[str]:
    """At the start of an ingest run, under the library lock: move each orphan back unless it is held. A dry run and
    `ingest status` only report. Returns the lines to print."""
    conn = st.open_readonly(state_path)
    try:
        found = find(out_dir, conn)
    finally:
        if conn is not None:
            conn.close()
    if not dry_run:
        for o in found:
            target = o.path.parent.parent / f"{o.item_key}.json"
            if o.held is None and not target.exists():
                o.path.rename(target)
                logger.info("put back %s from %s", o.item_key, o.path)
    return lines(found, moved=not dry_run)
