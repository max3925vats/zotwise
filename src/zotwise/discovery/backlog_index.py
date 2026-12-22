"""The index of the hub notes: `<discovery_dir>/Backlog.md` and `Backfill.md`, beside the folders they index.

One line per hub note with papers left: a link by its path from the vault root (the hub's own concept note has the
same name) and how many papers are unticked, and ticked and waiting to be added. Hubs stand under their concept map
area, in the map's order, the most unticked first; hubs outside the map come last, `Other` at their end. With no map
there is one list. Notes with nothing left are one closing count.

Unticked is a line with an open box above `## Added to library` whose paper is not in the library; ticked and waiting
is the same with a ticked box and no mark. Papers still listed without a box (from before the notes had boxes) are
counted in a line of their own, so their notes never read as finished.

The text stands between two markers and is rewritten only when it changed, the time it was counted aside; everything
outside the markers is kept. A failure to write it is a warning: the index never stops the run that refreshes it.
"""

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, List, Optional, Sequence, Set, Tuple

from ..config import Config
from .adds.papers import Papers
from .adds.ticks import OPEN_BOX, TICKED_BOX, is_marked, tagged_paper
from .hub_notes import FOLDERS, hub_notes
from .note import write_atomic
from .note_groups import Grouper, grouped, map_grouper
from .pastnotes import ADDED_HEADING

logger = logging.getLogger(__name__)

START, END = "<!-- zotwise:index:start -->", "<!-- zotwise:index:end -->"
OTHER = "Other"
COUNTED = "Counted "        # starts the one line whose change alone never rewrites the note
_HUB = re.compile(r"^hub: (.+)$", re.MULTILINE)


@dataclass(frozen=True)
class HubNote:
    hub: str
    link: str               # the note's path from the vault root, no `.md`
    unticked: int
    waiting: int
    boxless: int

    @property
    def hubs(self) -> Sequence[str]:
        return (self.hub,)


def _hub_name(text: str, path: Path) -> str:
    """The hub as the note's properties name it (the file name is a slug for some hubs)."""
    found = _HUB.search(text.split("\n---", 1)[0]) if text.startswith("---") else None
    if found:
        try:
            return str(json.loads(found.group(1)))
        except ValueError:
            return found.group(1).strip().strip("'\"") or path.stem
    return path.stem


def count_note(text: str, find: Callable[[int, str], Optional[int]], in_library: Set[int]) -> Tuple[int, int, int]:
    """(unticked, ticked and waiting, listed without a box), each paper once. `find`: the stored paper a line means,
    from its tag's number and its text; a line that finds none counts as a paper of its own."""
    unticked: Set[Tuple[str, int]] = set()
    waiting: Set[Tuple[str, int]] = set()
    boxless: Set[Tuple[str, int]] = set()
    for line in text.split("\n"):
        if line.rstrip() == ADDED_HEADING:
            break
        number = tagged_paper(line)
        if number is None or is_marked(line):
            continue
        found = find(number, line)
        if found is not None and found in in_library:
            continue
        paper = ("paper", found) if found is not None else ("tag", number)
        if TICKED_BOX.match(line):
            waiting.add(paper)
        elif OPEN_BOX.match(line):
            unticked.add(paper)
        elif line.startswith("- "):
            boxless.add(paper)
    return len(unticked - waiting), len(waiting), len(boxless - unticked - waiting)


def read_notes(cfg: Config, conn: sqlite3.Connection, folder: str) -> List[HubNote]:
    in_library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    papers = Papers(conn)
    out = []
    for path in hub_notes(cfg.vault_root / cfg.discovery_dir, (folder,)):
        text = path.read_text(encoding="utf-8")
        rel = str(PurePosixPath(cfg.discovery_dir) / folder / path.name)
        out.append(HubNote(_hub_name(text, path), str(PurePosixPath(cfg.discovery_dir) / folder / path.stem),
                           *count_note(text, lambda number, line: papers.find(number, line, rel),
                                       in_library)))
    return out


def _n(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _order(note: HubNote) -> Tuple[bool, int, int, str]:
    return (note.hub == OTHER, -note.unticked, -note.waiting, note.hub.lower())


def _line(note: HubNote) -> str:
    counts = f"{note.unticked:,} unticked" + (f", {note.waiting:,} ticked and waiting" if note.waiting else "")
    return f"- [[{note.link}|{note.hub}]]: {counts}"


def index_lines(folder: str, notes: Sequence[HubNote], place: Optional[Grouper], now: datetime) -> List[str]:
    """The block between the markers."""
    left = [n for n in notes if n.unticked or n.waiting]
    boxless = [n for n in notes if n.boxless]
    done = sum(1 for n in notes if not (n.unticked or n.waiting or n.boxless))
    lines = [f"# {folder}: papers left", "",
             f"{_n(sum(n.unticked for n in left), 'unticked paper', 'unticked papers')} and "
             f"{sum(n.waiting for n in left):,} ticked and waiting to be added, in "
             f"{_n(len(left), 'hub note', 'hub notes')}.", "",
             f"{COUNTED}{now.astimezone():%Y-%m-%d %H:%M}. Boxes ticked since then show after the next run or "
             "`zotwise discovery add-ticked`.", ""]
    if boxless:
        lines += [f"{_n(sum(n.boxless for n in boxless), 'paper', 'papers')} in "
                  f"{_n(len(boxless), 'hub note', 'hub notes')} still listed without a box, not counted above: "
                  f"`zotwise discovery {folder.lower()} notes --add-boxes` gives them one.", ""]
    if place is None:
        lines += [_line(n) for n in sorted(left, key=_order)] + ([""] if left else [])
    else:
        for area, groups in grouped(left, place):
            members = sorted((n for _, inside in groups for n in inside), key=_order)
            lines += [f"## {area}", "", *(_line(n) for n in members), ""]
    if done:
        lines += [f"{_n(done, 'hub note has', 'hub notes have')} nothing left.", ""]
    return lines


def _without_time(text: str) -> str:
    return "\n".join(line for line in text.split("\n") if not line.startswith(COUNTED))


def write_index(cfg: Config, conn: sqlite3.Connection, folder: str, now: datetime) -> bool:
    """Writes the folder's index when anything but its time changed; returns whether it did. No hub notes and no
    index yet: nothing to write."""
    path = cfg.vault_root / cfg.discovery_dir / f"{folder}.md"
    notes = read_notes(cfg, conn, folder)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if not notes and not old:
        return False
    block = "\n".join([START, *index_lines(folder, notes, map_grouper(cfg), now), END])
    # The start marker nearest above the first end marker: with one of them taken out by hand, what stands between
    # an older start marker and a later end marker can be the reader's own words.
    end = old.find(END)
    start = old.rfind(START, 0, end) if end >= 0 else -1
    if start >= 0:
        end += len(END)
        if _without_time(old[start:end]) == _without_time(block):
            return False
        text = old[:start] + block + old[end:]
    else:
        # A marker was taken out by hand, or the note is the reader's own: its text stays (a marker left alone goes,
        # so it can never pair with the new block's) and the index goes below.
        old = old.replace(START, "").replace(END, "")
        text = (old.rstrip("\n") + "\n\n" if old.strip() else "") + block + "\n"
    write_atomic(path, text)
    return True


def refresh_indexes(cfg: Config, conn: sqlite3.Connection, now: datetime, folders: Sequence[str] = FOLDERS) -> None:
    """Every step that writes hub notes or reads their ticks ends here. Never raises for an index it cannot make."""
    for folder in folders:
        try:
            write_index(cfg, conn, folder, now)
        except Exception as exc:       # whatever is wrong (a hand-edited map or index file too), the run goes on
            logger.warning("discovery notes: the index %s.md was not updated (%s); the notes themselves are fine",
                           folder, exc)


__all__ = ["END", "HubNote", "START", "count_note", "index_lines", "read_notes", "refresh_indexes", "write_index"]
