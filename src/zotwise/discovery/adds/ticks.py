"""Ticked papers in the Discovery notes, and marking their lines once handled.

Every paper line of a note read here starts with a box (`- [ ]`, inside the passed-over callout `> - [ ]`). A box
ticked (`[x]` or `[X]`) asks for the paper to be added to Zotero. The line's hidden tag, `<!-- cand_id: N -->` or
`` `#cN` `` as the reading-tick lists write it, and its DOI link name the paper (papers.py). Read, of any age:
weekly notes (`YYYY-MM-DD Discovery.md`, `... Discovery 2.md`), explore notes (every note in the `Explore` folder) and
the hub notes of the backlog and backfill (hub_notes.py). Calibration and trial notes are not: their boxes are
verdicts.

A handled line keeps its box ticked and gains a mark at its end: `added to Zotero, YYYY-MM-DD`,
`already in Zotero`, or `no identifier, not added`. A marked line is never read again. Only that exact text counts,
right after the tag or at the end of the line: the same words in a title, or in a note the reader typed, are not a
mark. Notes are rewritten atomically, and only when a line changed.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Tuple

from ..hub_notes import hub_notes
from ..note import write_atomic
from ..store import normalize_doi

WEEKLY_NOTE = re.compile(r"^\d{4}-\d{2}-\d{2} Discovery(?: \d+)?\.md$")
TICKED_BOX = re.compile(r"^(?:> )?- \[[xX]\] ")
OPEN_BOX = re.compile(r"^(?:> )?- \[ \] ")
HAS_BOX = re.compile(r"^(?:> )?- \[.\]")
_CAND = re.compile(r"<!-- cand_id: (\d+) -->|`#c(\d+)`")
ADDED_MARK = "added to Zotero"
ALREADY_MARK = "already in Zotero"
NO_IDENTIFIER_MARK = "no identifier, not added"
_DAY = r"\d{4}-\d{2}-\d{2}"
_MARK = rf"({ADDED_MARK}, {_DAY}|{ALREADY_MARK}|{NO_IDENTIFIER_MARK})"
# Right after the tag, whatever is typed behind it; a comma or question mark makes the words part of a sentence.
_AFTER_TAG = re.compile(rf"\s*{_MARK}(?=\s|$)")
# At the end of the line, where updating a past note may add the day the paper was saved.
_AT_END = re.compile(rf"(?:^|\s){_MARK}(?: \(added {_DAY}\))?\s*$")
_LINK = re.compile(r"\]\(https://doi\.org/(\S*)", re.IGNORECASE)
# zotwise labels its link with the DOI; one the reader typed beside it usually says something else.
_OWN_LABEL = re.compile(r"\[doi\.org/[^\[]*$", re.IGNORECASE)
_TITLE = re.compile(r"\*\*(.+?)\*\*")
# A paper's line opens with its title in bold; a task the reader typed does not.
_PAPER_LINE = re.compile(r"^(?:> )?- \[[xX]\] \*\*")


@dataclass(frozen=True)
class Tick:
    cand_id: int
    note: Path
    line: int           # 0-based line index in the note
    text: str = ""      # the line as read; empty for a tick from elsewhere than a note


class Ticked(NamedTuple):
    """The ticked paper lines of the notes, in note order."""

    waiting: List[Tick]             # tagged, no mark
    marked: List[Tick]              # tagged, marked as added or already there
    untagged: List[Tuple[Path, str]]        # (note, line): the tag is gone, and no mark


EXPLORE_FOLDER = "Explore"


def tick_notes(folder: Path) -> List[Path]:
    """The notes whose ticks are read: the weekly notes in the Discovery folder, oldest first, then the explore
    notes and the hub notes, by name."""
    if not folder.is_dir():
        return []
    weekly = sorted(p for p in folder.iterdir() if p.is_file() and WEEKLY_NOTE.match(p.name))
    explore = folder / EXPLORE_FOLDER
    found = sorted(p for p in explore.iterdir() if p.is_file() and p.suffix == ".md") if explore.is_dir() else []
    return weekly + found + hub_notes(folder)


def tag_match(line: str) -> Optional["re.Match[str]"]:
    """The line's hidden tag; group 1 is set for the comment form."""
    return _CAND.search(line)


def mark_of(line: str) -> Optional[str]:
    """zotwise's mark on the line, exactly as it writes one (module docstring); None when there is none."""
    tag = tag_match(line)
    start = tag.end() if tag else 0
    found = (_AFTER_TAG.match(line, start) if tag else None) or _AT_END.search(line, start)
    return found.group(1) if found else None


def is_marked(line: str) -> bool:
    return mark_of(line) is not None


def tagged_paper(line: str) -> Optional[int]:
    """The number in the line's hidden tag, if it has one."""
    m = tag_match(line)
    return int(m.group(1) or m.group(2)) if m else None


def line_dois(line: str) -> FrozenSet[str]:
    """What zotwise's DOI link on the line can be read as (normalised); empty when there is none. A DOI may hold
    brackets, so where the link ends is not certain: every reading that ends at a closing bracket is given, and only
    a real DOI finds a paper. One link is read, the first labelled as zotwise labels it, else the first; links the
    reader typed beside it, and any after the hidden comment, are not the paper's."""
    tag = tag_match(line)
    head = line[:tag.start()] if tag is not None and tag.group(1) else line
    links = list(_LINK.finditer(head))
    if not links:
        return frozenset()
    link = next((m for m in links if _OWN_LABEL.search(head, 0, m.start())), links[0])
    text = link.group(1)
    readings = (normalize_doi(text[:i]) for i, char in enumerate(text) if char == ")")
    return frozenset(doi for doi in readings if doi)


def title_of(line: str) -> str:
    """The title on a paper's line, or the start of the line when it holds none."""
    m = _TITLE.search(line)
    return m.group(1) if m else TICKED_BOX.sub("", line).strip()[:80]


def ticked(folder: Path) -> Ticked:
    out = Ticked([], [], [])
    for path in tick_notes(folder):
        for i, line in enumerate(path.read_text(encoding="utf-8").split("\n")):
            if not TICKED_BOX.match(line):
                continue
            number, mark = tagged_paper(line), mark_of(line)
            if number is None:
                if mark is None and _PAPER_LINE.match(line):
                    out.untagged.append((path, line))
            elif mark is None:
                out.waiting.append(Tick(number, path, i, line))
            elif mark != NO_IDENTIFIER_MARK:
                out.marked.append(Tick(number, path, i, line))
    return out


def read_ticks(folder: Path) -> List[Tick]:
    """Every ticked, tagged, unmarked line in the notes, in note order."""
    return ticked(folder).waiting


def _holds(line: str, cand_id: int) -> bool:
    """A ticked, unmarked line with this number in its tag."""
    if not TICKED_BOX.match(line) or is_marked(line):
        return False
    return tagged_paper(line) == cand_id


def _line_now(lines: Sequence[str], tick: Tick) -> Optional[int]:
    """Where the ticked line stands now: as it was read, there or elsewhere in the note; else, edited since, the
    line with its tag and its DOI link (two papers can carry one number, one of them merged away)."""
    if tick.line < len(lines) and lines[tick.line] == tick.text:
        return tick.line
    if tick.text in lines:
        return lines.index(tick.text)
    dois = line_dois(tick.text)
    found = [i for i, line in enumerate(lines) if _holds(line, tick.cand_id) and line_dois(line) == dois]
    return tick.line if tick.line in found else found[0] if found else None


def mark_lines(marks: Sequence[Tuple[Tick, str]]) -> List[Path]:
    """Appends each mark to its ticked line and rewrites each changed note atomically; a ticked line that is gone is
    left alone. Returns the notes rewritten."""
    by_note: Dict[Path, List[Tuple[Tick, str]]] = {}
    for tick, mark in marks:
        by_note.setdefault(tick.note, []).append((tick, mark))
    changed = []
    for path, inside in by_note.items():
        lines = path.read_text(encoding="utf-8").split("\n")
        touched = False
        for tick, mark in inside:
            at = _line_now(lines, tick)
            if at is not None:
                lines[at] = f"{lines[at].rstrip()} {mark}"
                touched = True
        if touched:
            write_atomic(path, "\n".join(lines))
            changed.append(path)
    return changed


def added_mark(day: str) -> str:
    return f"{ADDED_MARK}, {day}"


__all__ = ["ADDED_MARK", "ALREADY_MARK", "HAS_BOX", "NO_IDENTIFIER_MARK", "OPEN_BOX", "TICKED_BOX", "Tick", "Ticked",
           "added_mark", "is_marked", "line_dois", "mark_lines", "mark_of", "read_ticks", "tag_match",
           "tagged_paper", "tick_notes", "ticked", "title_of"]
