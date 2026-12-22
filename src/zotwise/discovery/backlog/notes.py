"""Backlog notes by hub: `<vault_root>/<discovery_dir>/Backlog/<hub>.md`.

After each `backlog triage` run (and by `discovery backlog notes`), every backlog read verdict (or close, before
paper-triage 0.3.0) not yet in a backlog note is added to the note of its first hub (no hub: `Other.md`), under a heading per alert year (the
newest alert that sighted it), newest year first, then by score. Items are the Sunday note's lines
(note.item_lines), each with a tick box (a ticked paper is added to Zotero, discovery/adds), `Found by:
scholar_alert (backlog)`, a preprint marked as not peer reviewed. Each listed item gets a `shown` row (section
`backlog`), so a save counts as a weekly one does (an unread paper never counts against it, labels.py), and past-note updating (pastnotes.py) moves saved papers to `## Added to library` in these notes too.

A note is never rebuilt. The first items create it; later items are inserted under their year heading (after the
last line of that year's section; the heading is added in year order when missing) and every other line stays as
written, hand edits and moves to Added to library included, the way pastnotes moves lines. A note is written only
when it gains items. The file name is the hub's file stem (render.concepts.hub_stem: the name, or its slug when not
filename-safe).

Backfill notes are the same, by source: `<discovery_dir>/Backfill/<hub>.md`, items judged in
backfill windows only (and backlog notes items judged in alert windows only, so neither set lists the other's
verdicts), headings per publication year (`candidates.year`), `Found by:` the item's backfill feeds, `shown`
section `backfill`, frontmatter `type: discovery-backfill`.

Members of this source's windows that a rank tried and could not score are never triaged, so no note lists them.
Their count goes in the summary line and in one line under the header of the source's `Other.md`, the note with
no hub: the only line a note ever has rewritten in place. It is added (with the note, when there is none yet)
when the count is above 0, changed when the count changes and removed at 0; every other line stays.

The index of these notes (backlog_index.py) is refreshed after every write here.

Backlog candidates whose preprint is in the library are listed apart, in one note of their own
(library_preprints.py), never in a hub's note.
"""

import dataclasses
import json
import re
import sqlite3
from collections import OrderedDict
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import AbstractSet, Callable, Dict, List, NamedTuple, Optional, Tuple

from ...config import Config
from ...render.concepts import hub_stem
from ..backlog_index import refresh_indexes
from ..feeds import BUILT
from ..hub_notes import BACKFILL_FOLDER, BACKLOG_FOLDER, CALIBRATION_PREFIX as NOTE_PREFIX
from ..library_preprints import write_backlog_note
from ..note import Item, _item, hub_linker, item_lines, write_atomic
from ..pastnotes import ADDED_HEADING
from ..labels import READ_LIKE_SQL
from ..queue import cut_ids
from .windows import ALERTS, BACKFILL, could_not_score_ids, ranked_version, windows

SECTION = "backlog"
# Starts the one line a note keeps up to date: found again by it, so it is changed or removed, never repeated.
UNSCORED_PREFIX = "Could not be scored:"
OTHER = "Other"
FOUND_BY = "Found by: scholar_alert."
UNKNOWN = "Unknown year"
HOW = ("Tick a paper's box to add it to Zotero on the next run or with `zotwise discovery add-ticked`; saving from its "
       "DOI link with the Zotero Connector works too. Papers in the library move to Added to library on the next run.")
_YEAR = re.compile(r"^## (\d{4}|Unknown year)$")

# Each item's score is the one under the version its triage batch recorded (the cold score), never a newer learned
# row a weekly run may have written for it.
_DUE = """
SELECT c.*, t.verdict, t.reason, t.hubs,
       (SELECT s.score FROM backlog_members m2 JOIN backlog_batches b2 USING (batch_no)
        JOIN scores s ON s.cand_id = m2.cand_id AND s.model_version = b2.model_version
        WHERE m2.cand_id = c.cand_id ORDER BY b2.batch_no DESC LIMIT 1) AS score
FROM candidates c JOIN triage t USING (cand_id)
WHERE c.in_library = 0 AND t.verdict IN """ + READ_LIKE_SQL + """
  AND t.time = (SELECT MAX(t2.time) FROM triage t2 WHERE t2.cand_id = c.cand_id)
  AND EXISTS (SELECT 1 FROM backlog_members m JOIN backlog_batches b USING (batch_no)
              JOIN backlog_windows w USING (window_id) WHERE m.cand_id = c.cand_id AND w.source = ?)
  AND NOT EXISTS (SELECT 1 FROM shown x WHERE x.cand_id = c.cand_id)
"""


class Kind(NamedTuple):
    """What differs between the backlog's and the backfill's notes."""

    folder: str
    section: str
    type: str
    title: str
    blurb: str


KINDS = {
    ALERTS: Kind(BACKLOG_FOLDER, SECTION, "discovery-backlog", "Backlog",
                 "Papers from the Scholar Alerts backlog that triage called read, by the year of the "
                 "alert that found them."),
    BACKFILL: Kind(BACKFILL_FOLDER, "backfill", "discovery-backfill", "Backfill",
                   "Papers from the backfill of past months that triage called read, by year of "
                   "publication."),
}


def note_name(hub: Optional[str]) -> str:
    stem = hub_stem(hub) if hub else OTHER
    if not stem or stem.startswith(NOTE_PREFIX):        # never the calibration note's name
        stem = f"Hub {stem}".strip()
    return f"{stem}.md"


def _alert_year(conn: sqlite3.Connection, cid: int) -> str:
    row = conn.execute("SELECT MAX(substr(m.alert_date, 1, 4)) FROM sightings g JOIN alert_messages m "
                       "ON m.msg_uid = g.detail WHERE g.cand_id = ? AND g.feed = 'scholar_alert'", (cid,)).fetchone()
    return str(row[0]) if row and row[0] else UNKNOWN


def _pub_year(row: sqlite3.Row) -> str:
    return str(row["year"]) if row["year"] else UNKNOWN


def _backfill_feeds(conn: sqlite3.Connection, cid: int) -> Tuple[str, ...]:
    """The feeds of the candidate's backfill sightings, in run order."""
    seen = {r[0] for r in conn.execute("SELECT DISTINCT g.feed FROM sightings g JOIN runs r ON r.run_id = g.run_id "
                                       "WHERE g.cand_id = ? AND r.kind = 'backfill'", (cid,))}
    return tuple(f for f in BUILT if f in seen) + tuple(sorted(seen - set(BUILT)))


def _lines(conn: sqlite3.Connection, row: sqlite3.Row, link: Callable[[str], str], source: str = ALERTS) -> List[str]:
    hubs = json.loads(row["hubs"] or "[]") if row["hubs"] else []
    item: Item = _item(conn, row, row["reason"] or "", row["verdict"], hubs)
    if source == BACKFILL:
        item = dataclasses.replace(item, feeds=_backfill_feeds(conn, int(row["cand_id"])))
    lines = item_lines(item, link, box=True)
    tail = lines[1].replace(FOUND_BY, "Found by: scholar_alert (backlog).") if source == ALERTS else lines[1]
    if row["is_preprint"]:
        tail += " Preprint, not peer reviewed."
    return [lines[0], tail]


def _year_key(year: str) -> Tuple[bool, str]:
    return (year != UNKNOWN, year)            # Unknown year sorts below every dated year


def note_header(hub: str, day: str, source: str = ALERTS) -> str:
    kind = KINDS[source]
    return "\n".join(["---", f"type: {kind.type}", f"hub: {json.dumps(hub)}", f"created: {day}", "---",
                      f"# {kind.title}: {hub}", "",
                      f"{kind.blurb} {HOW}", ""])


def insert_items(text: str, by_year: Dict[str, List[str]]) -> str:
    """Inserts each year's item lines at the end of that year's section, adding the heading in year order (newest
    first, above Added to library) when missing. No existing line is changed, moved or dropped."""
    lines = text.split("\n")
    for year in sorted(by_year, key=_year_key, reverse=True):
        new = by_year[year]
        heading = f"## {year}"
        bound = lines.index(ADDED_HEADING) if ADDED_HEADING in lines else len(lines)
        if heading in lines[:bound]:
            i = lines.index(heading)
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
            while end > i + 1 and not lines[end - 1].strip():      # after the section's last non-blank line
                end -= 1
            lines[end:end] = new
            continue
        # Before the first older year heading, else before Added to library, else at the end.
        pos = next((j for j in range(bound) if (m := _YEAR.match(lines[j])) and _year_key(m.group(1)) < _year_key(year)),
                   bound)
        if pos == len(lines):
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ["", heading, "", *new, ""]
        else:
            lines[pos:pos] = [heading, "", *new, ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def _score_order(r: sqlite3.Row) -> Tuple[bool, float, int]:
    return (r["score"] is None, -(r["score"] or 0.0), int(r["cand_id"]))


def notes_folder(cfg: Config, source: str = ALERTS) -> Path:
    return cfg.vault_root / cfg.discovery_dir / KINDS[source].folder


def unscored_count(conn: sqlite3.Connection, source: str, skip: AbstractSet[int]) -> int:
    """Members of this source's windows a rank tried and could not score, each paper once however many windows
    hold it (windows may overlap; `skip`: the cuts that are on)."""
    try:
        return len(set().union(*(could_not_score_ids(conn, w, ranked_version(conn, w, skip), skip)
                                 for w in windows(conn, source))))
    except sqlite3.OperationalError:
        return 0        # a store with no backlog tables yet


def write_backlog_notes(cfg: Config, conn: sqlite3.Connection, now: datetime, source: str = ALERTS,
                        skip: Optional[AbstractSet[int]] = None) -> str:
    """Adds every new read verdict of this source's windows to its hub's note; returns one summary line
    (empty when nothing was new and no member was left unscored). `skip`: the cuts that are on, worked out here
    when the caller has not."""
    if skip is None:
        skip = cut_ids(cfg, conn)
    unscored = unscored_count(conn, source, skip)
    tail = (f"{unscored} {'backfill' if source == BACKFILL else 'backlog'} candidates could not be scored, so no "
            "note lists them" if unscored else "")
    line = _write(cfg, conn, now, source)
    _unscored_line(cfg, now, source, unscored)
    refresh_indexes(cfg, conn, now, (KINDS[source].folder,))
    return "; ".join(x for x in (line, tail) if x)


def unscored_text(n: int) -> str:
    return (f"{UNSCORED_PREFIX} {n} {'candidate' if n == 1 else 'candidates'} in these windows had nothing to "
            "score (no title to embed), so triage never sees them and no note lists them.")


def set_unscored_line(text: str, n: int) -> str:
    """The note's text with its count line set to `n` (removed at 0): replaced where it is, else added before the
    first `## ` heading. No other line changes."""
    lines = text.split("\n")
    at = next((i for i, ln in enumerate(lines) if ln.startswith(UNSCORED_PREFIX)), None)
    if at is not None:
        if n:
            lines[at] = unscored_text(n)
        else:
            # The blank line added with it goes with it.
            del lines[at:at + 2 if at + 1 < len(lines) and not lines[at + 1].strip() else at + 1]
        return "\n".join(lines)
    if not n:
        return text
    pos = next((i for i, ln in enumerate(lines) if ln.startswith("## ")), None)
    if pos is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", unscored_text(n), ""]
    else:
        lines[pos:pos] = [unscored_text(n), ""]
    return "\n".join(lines)


def _unscored_line(cfg: Config, now: datetime, source: str, n: int) -> None:
    """Keeps the count line of the source's `Other.md` at `n`; makes the note (header only) only for a count."""
    path = notes_folder(cfg, source) / note_name(None)
    if not path.exists() and not n:
        return
    text = (path.read_text(encoding="utf-8") if path.exists()
            else note_header(OTHER, now.astimezone().date().isoformat(), source))
    new = set_unscored_line(text, n)
    if new != text or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, new)


def _write(cfg: Config, conn: sqlite3.Connection, now: datetime, source: str) -> str:
    kind = KINDS[source]
    day = now.astimezone().date().isoformat()
    published = write_backlog_note(cfg, conn, day, write_atomic) if source == ALERTS else ""
    try:
        due = conn.execute(_DUE, (source,)).fetchall()
    except sqlite3.OperationalError:
        return published   # a store with no triage tables yet
    if not due:
        return published
    folder = notes_folder(cfg, source)
    folder.mkdir(parents=True, exist_ok=True)
    groups: "OrderedDict[str, Tuple[str, List[sqlite3.Row]]]" = OrderedDict()
    for row in due:
        hubs = json.loads(row["hubs"] or "[]")
        hub = hubs[0] if hubs else OTHER
        groups.setdefault(note_name(hubs[0] if hubs else None), (hub, []))[1].append(row)
    link = hub_linker(cfg)
    for name, (hub, rows) in groups.items():
        rel = str(PurePosixPath(cfg.discovery_dir) / kind.folder / name)
        path = folder / name
        by_year: Dict[str, List[str]] = {}
        for r in sorted(rows, key=_score_order):
            year = _pub_year(r) if source == BACKFILL else _alert_year(conn, int(r["cand_id"]))
            by_year.setdefault(year, []).extend(_lines(conn, r, link, source))
        text = path.read_text(encoding="utf-8") if path.exists() else note_header(hub, day, source)
        write_atomic(path, insert_items(text, by_year))
        conn.executemany("INSERT OR REPLACE INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?,?,?,?,?)",
                         [(int(r["cand_id"]), day, kind.section, r["doi"], rel) for r in rows])
        # Committed per note, right after its write: a stop before the next note leaves none of these items
        # unrecorded, so the next notes run does not list them in this note again.
        conn.commit()
    line = (f"{kind.title} notes: {len(due)} new items in {len(groups)} notes ("
            + ", ".join(sorted(groups)) + f") in {Path(cfg.discovery_dir) / kind.folder}")
    return f"{line}; {published}" if published else line


__all__ = ["HOW", "KINDS", "UNSCORED_PREFIX", "insert_items", "note_header", "note_name", "notes_folder",
           "set_unscored_line", "unscored_count", "unscored_text", "write_backlog_notes"]
