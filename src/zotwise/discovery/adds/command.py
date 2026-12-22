"""Adding the papers ticked in the Discovery notes (weekly, explore, backlog and backfill) to Zotero.

Run at the start of every real discovery run and every weekly run, and by hand with `zotwise discovery
add-ticked [--dry-run]`. Off while `discovery_add_collection` is empty. Each ticked paper (adds/ticks.py) is:
- left waiting when its tag and its DOI link find no one stored paper (adds/papers.py), the line untouched;
- marked `already in Zotero` when the inventory just read from Zotero has it or its twin (adds/dedupe.py), or
  when it was added or found before (`zotero_adds`, so a paper ticked in two notes is added once); a second tick
  of the same paper in the same run is marked only once the first tick's add succeeded, and waits with it when
  that add fails;
- skipped when the store knows it by no DOI, arXiv ID, PMID, PMC ID or ISBN (adds/item.py), its line marked
  `no identifier, not added` and counted: Zotero could neither fill in nor find a PDF for such an item;
- otherwise created in the add collection (made when missing) through the local API (zotero/localwrite.py),
  recorded in `zotero_adds` and marked `added to Zotero, YYYY-MM-DD`.
When Zotero does not answer or cannot take writes, no paper is added and no line is marked added: every tick
that needs a write waits for the next run. Lines that need no write are still marked, `already in Zotero` (from
the last library snapshot) and `no identifier, not added`.
From there on a tick goes by the paper found; the mark goes on the ticked line, found by the tag it carries.

Each run and each dry run also names the ticked lines it leaves, by note and title: those whose paper it cannot find,
those whose tag is gone, and those marked as added or already there though no run handled that paper and the library
does not have it (the words were typed by hand). A dry run reports what it would do and changes nothing. The added paper is a library paper from the next
inventory on, so the labels sync counts it as a save, by its DOI.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, TextIO, Tuple

from ...config import Config
from ...console import cut, detail, say
from ...net.http import JsonClient
from ...zotero.localwrite import LocalWriteError, LocalWriter, ZoteroNotAnswering
from ..store import set_state
from .dedupe import Library, existing_key
from .item import candidate_row, crossref_extra, has_identifier, zotero_item
from .papers import Papers
from .ticks import (ALREADY_MARK, NO_IDENTIFIER_MARK, Tick, Ticked, added_mark, line_dois, mark_lines, ticked, title_of)

ADDED, ALREADY = "added", "already"
TICKED_LEFT = "ticked_left"         # store_state: how many ticked lines the last real run left
NOT_FOUND = "no one stored paper matches its tag and DOI link"
NO_TAG = "its hidden tag is gone"
TYPED = "marked by hand: not in Zotero, and no run added it"
PDF_HINT = ('In Zotero, select the "{name}" collection, select these items, right-click and choose '
            '"Find Available PDFs".')


@dataclass(frozen=True)
class Left:
    """A ticked line the run did not act on."""

    note: str           # the note's path inside the Discovery folder, no `.md`
    title: str
    why: str


@dataclass
class AddResult:
    added: List[str] = field(default_factory=list)          # titles
    already: int = 0
    waiting: int = 0
    left: List[Left] = field(default_factory=list)          # ticked lines not acted on
    no_identifier: List[str] = field(default_factory=list)  # titles skipped: nothing to find them by
    why_waiting: str = ""
    notes_changed: int = 0
    # A dry run, the count before `--list` asks included: `waiting` then holds the papers a real run would add.
    dry_run: bool = False

    def line(self) -> str:
        if self.dry_run:
            bits = [f"{self.waiting} to add", f"{self.already} already in Zotero"]
        else:
            bits = [f"{len(self.added)} added to Zotero", f"{self.already} already in Zotero"]
        if self.no_identifier:
            bits.append(f"{len(self.no_identifier)} with no identifier, not added")
        if self.waiting and not self.dry_run:
            bits.append(f"{self.waiting} waiting ({self.why_waiting})")
        if self.left:
            bits.append(f"{len(self.left)} ticked line{'s' if len(self.left) != 1 else ''} left")
        return "Ticked papers: " + ", ".join(bits)


def collection_key(collections: Sequence[Mapping[str, Any]], name: str) -> Optional[str]:
    """The key of the collection with this name, a top-level one first; None when there is none."""
    named = [c for c in collections if c.get("name") == name and c.get("key")]
    named.sort(key=lambda c: bool(c.get("parent_key")))
    return str(named[0]["key"]) if named else None


def _record(conn: sqlite3.Connection, cand_id: int, item_key: str, outcome: str, note: str, now: str) -> None:
    conn.execute("INSERT OR IGNORE INTO zotero_adds (cand_id, item_key, outcome, added_at, note_file) "
                 "VALUES (?,?,?,?,?)", (cand_id, item_key, outcome, now, note))


def _recorded(conn: sqlite3.Connection, cand_id: int) -> Optional[Tuple[Any, ...]]:
    """The tick's earlier outcome, if any; none on a store opened read-only from before the table (a dry run)."""
    try:
        return conn.execute("SELECT item_key FROM zotero_adds WHERE cand_id = ?", (cand_id,)).fetchone()
    except sqlite3.OperationalError:
        return None


def add_ticked(cfg: Config, conn: sqlite3.Connection, items: Sequence[Mapping[str, Any]],
               collections: Sequence[Mapping[str, Any]], make_writer: Callable[[], LocalWriter],
               crossref: Optional[JsonClient], today: date, out: Optional[TextIO] = None,
               dry_run: bool = False, ticks: Optional[Sequence[Tick]] = None, source: Optional[str] = None
               ) -> AddResult:
    """Handles every waiting tick (module docstring). `items` and `collections` are the inventory just read.
    `ticks` and `source`: ticks from elsewhere than the notes (a reading-tick list), recorded under `source`; no
    note line is marked for them."""
    result = AddResult()
    name = cfg.discovery_add_collection
    if not name:
        say("Ticked papers: off (discovery_add_collection is empty)", out)
        return result
    folder = cfg.vault_root / cfg.discovery_dir
    lines = ticked(folder) if ticks is None else Ticked(list(ticks), [], [])
    papers = Papers(conn)
    library = Library.of(items)
    stamp = datetime.now(timezone.utc).isoformat()
    marks: List[Tuple[Tick, str]] = []
    to_add: List[Tuple[Tick, sqlite3.Row]] = []
    repeats: List[Tuple[Tick, int]] = []        # a paper's later ticks in this run, settled by its first tick's add
    found = [(tick, papers.find(tick.cand_id, tick.text, source or _rel(cfg, tick))) for tick in lines.waiting]
    # Every DOI a paper is ticked under, before any tick is settled: the library may hold it under the one that only a
    # later line names, and all ticks of a paper must agree.
    under: Dict[int, Set[str]] = {}
    for tick, paper in found:
        if paper is not None:
            under.setdefault(paper, set()).update(line_dois(tick.text))
    for tick, paper in found:
        rel = source or _rel(cfg, tick)
        row = candidate_row(conn, paper) if paper is not None else None
        if paper is None or row is None:
            result.left.append(Left(_name(cfg, tick.note), title_of(tick.text) or f"number {tick.cand_id}", NOT_FOUND))
            continue
        done = _recorded(conn, paper)
        there = done[0] if done else _in_library(conn, row, under[paper], library)
        if there:
            result.already += 1
            marks.append((tick, ALREADY_MARK))
            if not done and not dry_run:
                _record(conn, paper, str(there), ALREADY, rel, stamp)
            continue
        if not has_identifier(row):
            result.no_identifier.append(str(row["title"]))
            marks.append((tick, NO_IDENTIFIER_MARK))
            continue
        if any(r["cand_id"] == paper for _, r in to_add):
            repeats.append((tick, paper))
            continue
        to_add.append((tick, row))
    result.left += _left_untouched(cfg, conn, lines, papers, library)
    if dry_run:
        would = []
        for tick, row in to_add:
            if existing_key(conn, row, library):
                result.already += 1             # its twin above would be added first
                continue
            library.add(row["doi"], row["title_key"], "to add")
            would.append((tick, row))
        to_add = would
        result.waiting, result.dry_run = len(to_add), True
        # A paper's later ticks are marked already in Zotero once its first tick's add is made, so the dry run
        # counts them as the real run would when its adds succeed.
        result.already += len(repeats)
        for _tick, row in to_add:
            say(f"  would add: {row['title']}", out)
        for title in result.no_identifier:
            say(f"  {NO_IDENTIFIER_MARK}: {title}", out)
        _report(result, out)
        return result
    added = _add(cfg, conn, to_add, collections, make_writer, crossref, today, stamp, library, marks, result,
                 out, source) if to_add else set()
    for tick, paper in repeats:
        # Only an add that happened makes the later tick "already in Zotero"; when it failed, both wait and the
        # next run tries the paper again.
        if paper in added:
            result.already += 1
            marks.append((tick, ALREADY_MARK))
        else:
            result.waiting += 1
    if source is None:
        result.notes_changed = len(mark_lines(marks))
        set_state(conn, TICKED_LEFT, str(len(result.left)))
    conn.commit()
    _report(result, out)
    return result


def _add(cfg: Config, conn: sqlite3.Connection, to_add: List[Tuple[Tick, sqlite3.Row]],
         collections: Sequence[Mapping[str, Any]], make_writer: Callable[[], LocalWriter],
         crossref: Optional[JsonClient], today: date, stamp: str, library: Library,
         marks: List[Tuple[Tick, str]], result: AddResult, out: Optional[TextIO], source: Optional[str] = None
         ) -> Set[int]:
    """Creates each paper in the add collection; returns the cand_ids now in Zotero."""
    added: Set[int] = set()
    try:
        writer = make_writer()
        target = collection_key(collections, cfg.discovery_add_collection)
        if target is None:
            target = writer.create_collection(cfg.discovery_add_collection)
            say(f'Created the Zotero collection "{cfg.discovery_add_collection}"', out)
    except (ZoteroNotAnswering, LocalWriteError) as exc:
        result.waiting, result.why_waiting = len(to_add), str(exc)
        return added
    for tick, row in to_add:
        paper = int(row["cand_id"])
        # Its preprint or published twin may have been added a moment ago: they are two candidates, one paper.
        twin = existing_key(conn, row, library)
        if twin:
            _record(conn, paper, twin, ALREADY, source or _rel(cfg, tick), stamp)
            result.already += 1
            marks.append((tick, ALREADY_MARK))
            added.add(paper)
            continue
        item = zotero_item(row, crossref_extra(crossref, row["doi"]), target)
        try:
            key = writer.create_item(item)
        except (ZoteroNotAnswering, LocalWriteError) as exc:
            result.waiting += 1
            result.why_waiting = str(exc)
            continue
        _record(conn, paper, key, ADDED, source or _rel(cfg, tick), stamp)
        conn.commit()       # at once: an item made in Zotero is never made again, whatever stops the run later
        library.add(row["doi"], row["title_key"], key)
        marks.append((tick, added_mark(today.isoformat())))
        result.added.append(str(row["title"]))
        added.add(paper)
    return added


def _in_library(conn: sqlite3.Connection, row: sqlite3.Row, dois: AbstractSet[str], library: Library) -> Optional[str]:
    """The paper's Zotero item, or its twin's. The DOIs its lines name count too: one can be a preprint's that the
    published version it was merged into does not name."""
    return existing_key(conn, row, library) or next(
        (library.by_doi[d] for d in sorted(dois) if d in library.by_doi), None)


def _left_untouched(cfg: Config, conn: sqlite3.Connection, lines: Ticked, papers: Papers, library: Library
                    ) -> List[Left]:
    """Ticked lines that ask for nothing as they stand: the tag gone, or marked by hand."""
    out = [Left(_name(cfg, note), title_of(line), NO_TAG) for note, line in lines.untagged]
    for tick in lines.marked:
        paper = papers.find(tick.cand_id, tick.text, _rel(cfg, tick))
        if paper is not None and _recorded(conn, paper):
            continue
        row = candidate_row(conn, paper) if paper is not None else None
        held = _in_library(conn, row, line_dois(tick.text), library) if row is not None else \
            any(d in library.by_doi for d in line_dois(tick.text))
        if not held:
            out.append(Left(_name(cfg, tick.note), title_of(tick.text), TYPED if row is not None else NOT_FOUND))
    return out


def _name(cfg: Config, note: Path) -> str:
    try:
        return note.relative_to(cfg.vault_root / cfg.discovery_dir).with_suffix("").as_posix()
    except ValueError:
        return note.name


def _rel(cfg: Config, tick: Tick) -> str:
    """The note a tick came from, vault-relative (an explore note sits one folder down)."""
    folder = cfg.vault_root / cfg.discovery_dir
    try:
        return str(PurePosixPath(cfg.discovery_dir) / tick.note.relative_to(folder).as_posix())
    except ValueError:
        return str(PurePosixPath(cfg.discovery_dir) / tick.note.name)


def _report(result: AddResult, out: Optional[TextIO]) -> None:
    say(result.line(), out)
    for title in result.added:
        say(f"  added: {title}", out)
    if result.left:
        say("Ticked lines left as they are:", out)
        rows = [f"  {x.note}: {x.title} ({x.why})" for x in result.left]
        shown = cut(rows)
        for row in shown:
            say(row, out)
        if len(shown) < len(rows):
            for row in rows[len(shown) - 1:]:
                detail(row, out)            # the rest, for the run log


def waiting_for_pdf(conn: sqlite3.Connection, items: Sequence[Mapping[str, Any]]) -> List[str]:
    """Titles of papers added from ticks whose Zotero item has no PDF yet (or is not in the inventory yet)."""
    with_pdf = {str(i.get("item_key")) for i in items
                if any(a.get("is_pdf") for a in (i.get("attachments") or []))}
    try:
        rows = conn.execute("SELECT a.item_key, c.title FROM zotero_adds a JOIN candidates c USING (cand_id) "
                            "WHERE a.outcome = ? ORDER BY a.added_at, a.cand_id", (ADDED,)).fetchall()
    except sqlite3.OperationalError:
        return []           # a store opened read-only from before the table
    return [str(r[1]) for r in rows if str(r[0]) not in with_pdf]


def pdf_lines(titles: Sequence[str], collection: str) -> List[str]:
    """The weekly note's list of added papers waiting for a PDF; none when there are none."""
    if not titles:
        return []
    return (["## Added from your ticks, waiting for a PDF", ""] + [f"- {t}" for t in titles]
            + ["", PDF_HINT.format(name=collection), ""])


def add_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    """Papers added and found already, over all runs (status)."""
    try:
        rows = conn.execute("SELECT outcome, COUNT(*) FROM zotero_adds GROUP BY outcome").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(r[0]): int(r[1]) for r in rows}


__all__ = ["ADDED", "ALREADY", "AddResult", "Left", "PDF_HINT", "TICKED_LEFT", "add_counts", "add_ticked", "collection_key", "pdf_lines",
           "waiting_for_pdf"]
