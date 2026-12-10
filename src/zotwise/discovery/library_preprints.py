"""Published versions of preprints the library holds: their own short note section.

A candidate whose preprint is a library item (`library_has_preprint`, set by mark_in_library) counts as in the
library, so it is never triaged; it is listed once, in its own section, with both DOIs and the library item's
title, so the reader can swap the Zotero item by hand (zotwise only reads Zotero). Each listed candidate gets a
`shown` row in SECTION, which is not a verdict section: never an unsaved negative.

The Sunday note lists those with a weekly sighting; the backlog lists the rest in one note of its own,
`<discovery_dir>/Backlog/Published versions of library preprints.md`.
"""

import sqlite3
from pathlib import Path, PurePosixPath
from typing import Callable, List, Sequence

from ..config import Config
from .store import WEEKLY_SIGHTING

SECTION = "library_preprint"
TITLE = "Published version of a preprint in your library"
BACKLOG_NOTE = "Published versions of library preprints.md"

_DUE = """
SELECT c.* FROM candidates c
WHERE c.library_has_preprint = 1 AND c.preprint_doi IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM shown x WHERE x.cand_id = c.cand_id AND x.section = ?)
"""


def due(conn: sqlite3.Connection, weekly: bool) -> List[sqlite3.Row]:
    """Not yet listed: with a weekly sighting (the Sunday note), or without one (the backlog note)."""
    sql = _DUE + (" AND " if weekly else " AND NOT ") + WEEKLY_SIGHTING + " ORDER BY c.cand_id"
    try:
        return conn.execute(sql, (SECTION,)).fetchall()
    except sqlite3.OperationalError:
        return []             # a store read-only from before the columns


def lines(rows: Sequence[sqlite3.Row]) -> List[str]:
    """The section: heading, one line per candidate, a blank line; nothing when there are none."""
    if not rows:
        return []
    out = [f"## {TITLE}", ""]
    for r in rows:
        title = " ".join(str(r["title"] or "Untitled").split())
        held = " ".join(str(r["library_preprint_title"] or "").split())
        out.append(f"- [{title}](https://doi.org/{r['doi']}) is the published version of "
                   f"[{r['preprint_doi']}](https://doi.org/{r['preprint_doi']}), in your library"
                   + (f" as {held}." if held else ".") + f" <!-- cand_id: {r['cand_id']} -->")
    return out + [""]


def record_shown(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row], day: str, note_file: str) -> None:
    conn.executemany("INSERT OR REPLACE INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?,?,?,?,?)",
                     [(int(r["cand_id"]), day, SECTION, r["doi"], note_file) for r in rows])


def write_backlog_note(cfg: Config, conn: sqlite3.Connection, day: str, write: Callable[[Path, str], None]) -> str:
    """Appends the backlog's due candidates to their note (created with a heading the first time); returns one
    summary line, empty when there were none. `write` is the notes' atomic writer."""
    rows = due(conn, weekly=False)
    if not rows:
        return ""
    folder = cfg.vault_root / cfg.discovery_dir / "Backlog"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / BACKLOG_NOTE
    head = f"---\ntype: discovery-backlog\ndate: {day}\n---\n# {TITLE}\n\n" if not path.exists() else ""
    old = path.read_text(encoding="utf-8") if path.exists() else head
    body = [x for x in lines(rows) if not x.startswith("## ")]
    text = old.rstrip("\n") + "\n" + "\n".join(body).strip("\n") + "\n"
    write(path, text)
    record_shown(conn, rows, day, str(PurePosixPath(cfg.discovery_dir) / "Backlog" / BACKLOG_NOTE))
    conn.commit()
    return f"Published versions of library preprints: {len(rows)} listed in {Path(cfg.discovery_dir) / 'Backlog'}"


__all__ = ["BACKLOG_NOTE", "SECTION", "TITLE", "due", "lines", "record_shown", "write_backlog_note"]
