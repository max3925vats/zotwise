"""Ticked papers in the weekly Discovery notes, and marking their lines once handled.

Every paper line of a weekly note starts with a box (`- [ ]`, inside the passed-over callout `> - [ ]`). A box
ticked (`[x]` or `[X]`) asks for the paper to be added to Zotero. The paper is named by the line's hidden tag:
`<!-- cand_id: N -->`, or `` `#cN` `` as the reading-tick lists write it. Only weekly notes
(`YYYY-MM-DD Discovery.md`, `... Discovery 2.md`) and explore notes (every note in the `Explore` folder) are read,
of any age; backlog, backfill and trial notes are not.

A handled line keeps its box ticked and gains a mark at its end: `added to Zotero, YYYY-MM-DD`,
`already in Zotero`, or `no identifier, not added`. A marked line is never read again. Notes are rewritten atomically, and only when a line
changed.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Tuple

from ..note import write_atomic

WEEKLY_NOTE = re.compile(r"^\d{4}-\d{2}-\d{2} Discovery(?: \d+)?\.md$")
_TICKED = re.compile(r"^(?:> )?- \[[xX]\] ")
_CAND = re.compile(r"<!-- cand_id: (\d+) -->|`#c(\d+)`")
ADDED_MARK = "added to Zotero"
ALREADY_MARK = "already in Zotero"
NO_IDENTIFIER_MARK = "no identifier, not added"


@dataclass(frozen=True)
class Tick:
    cand_id: int
    note: Path
    line: int           # 0-based line index in the note


EXPLORE_FOLDER = "Explore"


def weekly_notes(folder: Path) -> List[Path]:
    """The weekly notes in the Discovery folder, oldest first, then the explore notes by name."""
    if not folder.is_dir():
        return []
    weekly = sorted(p for p in folder.iterdir() if p.is_file() and WEEKLY_NOTE.match(p.name))
    explore = folder / EXPLORE_FOLDER
    found = sorted(p for p in explore.iterdir() if p.is_file() and p.suffix == ".md") if explore.is_dir() else []
    return weekly + found


def _marked(line: str) -> bool:
    return ADDED_MARK in line or ALREADY_MARK in line or NO_IDENTIFIER_MARK in line


def read_ticks(folder: Path) -> List[Tick]:
    """Every ticked, unmarked paper line in the weekly notes, in note order."""
    out = []
    for path in weekly_notes(folder):
        for i, line in enumerate(path.read_text(encoding="utf-8").split("\n")):
            if not _TICKED.match(line) or _marked(line):
                continue
            m = _CAND.search(line)
            if m:
                out.append(Tick(int(m.group(1) or m.group(2)), path, i))
    return out


def ticked_line_count(folder: Path) -> int:
    """Ticked lines with no paper tag (reported, never acted on)."""
    count = 0
    for path in weekly_notes(folder):
        for line in path.read_text(encoding="utf-8").split("\n"):
            if _TICKED.match(line) and not _marked(line) and not _CAND.search(line) and "**" in line:
                count += 1
    return count


def _holds(line: str, cand_id: int) -> bool:
    """A ticked, unmarked line of this paper."""
    if not _TICKED.match(line) or _marked(line):
        return False
    m = _CAND.search(line)
    return m is not None and int(m.group(1) or m.group(2)) == cand_id


def mark_lines(marks: Mapping[Path, Mapping[int, Tuple[int, str]]]) -> List[Path]:
    """Appends each mark to its paper's line and rewrites each changed note atomically. The line is found by
    its index when it still holds that paper's tag, else by the tag (the note was edited since it was read); a
    paper whose ticked line is gone is left alone. Returns the notes rewritten."""
    changed = []
    for path, by_line in marks.items():
        lines = path.read_text(encoding="utf-8").split("\n")
        touched = False
        for i, (cand_id, mark) in by_line.items():
            at = i if i < len(lines) and _holds(lines[i], cand_id) else \
                next((j for j, line in enumerate(lines) if _holds(line, cand_id)), None)
            if at is not None:
                lines[at] = f"{lines[at].rstrip()} {mark}"
                touched = True
        if touched:
            write_atomic(path, "\n".join(lines))
            changed.append(path)
    return changed


def group_marks(pairs: List[Tuple[Tick, str]]) -> Dict[Path, Dict[int, Tuple[int, str]]]:
    """[(Tick, mark)] -> note -> line read -> (paper, mark)."""
    out: Dict[Path, Dict[int, Tuple[int, str]]] = {}
    for tick, mark in pairs:
        out.setdefault(tick.note, {})[tick.line] = (tick.cand_id, mark)
    return out


def added_mark(day: str) -> str:
    return f"{ADDED_MARK}, {day}"


__all__ = ["ADDED_MARK", "ALREADY_MARK", "NO_IDENTIFIER_MARK", "Tick", "added_mark", "group_marks", "mark_lines", "read_ticks",
           "ticked_line_count", "weekly_notes"]
