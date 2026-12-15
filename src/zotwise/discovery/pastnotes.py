"""Updating past Sunday notes: after the labels sync, every listed item whose paper is now
in the library moves to a final section `## Added to library`, marked `(added YYYY-MM-DD)`, in the order added.

Which items: `shown` rows of positive candidates with a DOI and a note file that have not been moved yet. The first
run after this is built therefore backfills every saved paper in every existing note, and later runs move only the
new saves. The item is found by its DOI link on the line (never by title), so a note edited by hand still gets
updated; the item is its line and the indented `Why:` line under it. An item in the collapsed passed-over callout
(each line starting `> `) moves too, without the callout's `> `. Every other line stays as written, empty
sections and hub headings included. A DOI whose line is gone is left alone, listed in the run log, and marked so
it is not looked for again. A note with nothing to move is not touched; a rewrite is atomic. Trial notes
(`Triage trial ...`) are never touched.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from ..console import cut
from .labels import POS, SAVE
from .note import write_atomic

ADDED_HEADING = "## Added to library"
MISSING = "missing"
TRIAL_PREFIX = "Triage trial"
QUOTE = "> "            # a line inside the passed-over callout


@dataclass
class MoveStats:
    moved: int = 0                                  # items moved, over all notes
    notes_changed: List[str] = field(default_factory=list)
    missing: List[Tuple[str, str]] = field(default_factory=list)      # (note, DOI) whose line was gone

    def lines(self) -> List[str]:
        out = [f"Past notes: {self.moved} items moved to Added to library, {len(self.notes_changed)} notes changed"]
        out += cut([f"  changed: {n}" for n in self.notes_changed])
        out += cut([f"  line not found, left alone: {doi} in {n}" for n, doi in self.missing])
        return out


def _link(doi: str) -> str:
    return f"](https://doi.org/{doi.lower()})"


def _find(lines: List[str], doi: str, end: int) -> Optional[int]:
    """The index of the item line carrying this DOI's link, before `end` (the Added to library heading)."""
    want = _link(doi)
    for i in range(end):
        line = _unquoted(lines[i])
        if line.startswith("- ") and want in line.lower():
            return i
    return None


def _unquoted(line: str) -> str:
    return line[len(QUOTE):] if line.startswith(QUOTE) else line


def _block_end(lines: List[str], start: int) -> int:
    """One past the item's last line: its own line and the indented lines under it."""
    quoted = lines[start].startswith(QUOTE)
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if quoted:
            if not line.startswith(QUOTE):
                break
            line = line[len(QUOTE):]
        if not (line.startswith("  ") and line.strip()):
            break
        end += 1
    return end


def move_items(text: str, saves: List[Tuple[str, date]]) -> Tuple[str, List[str], List[str]]:
    """Moves each (DOI, day added) item, in the order given, to the end of Added to library. Returns the new text,
    the DOIs moved and the DOIs whose line was not found."""
    lines = text.split("\n")
    trailing = lines and lines[-1] == ""
    if trailing:
        lines.pop()
    heading = lines.index(ADDED_HEADING) if ADDED_HEADING in lines else len(lines)
    moved: List[str] = []
    missing: List[str] = []
    blocks: List[List[str]] = []
    for doi, day in saves:
        i = _find(lines, doi, heading)
        if i is None:
            missing.append(doi)
            continue
        end = _block_end(lines, i)
        block = [_unquoted(line) for line in lines[i:end]]
        del lines[i:end]
        heading -= end - i
        block[0] = f"{block[0]} (added {day.isoformat()})"
        blocks.append(block)
        moved.append(doi)
    if not blocks:
        return text, moved, missing
    if heading == len(lines):
        while lines and lines[-1] == "":
            lines.pop()
        lines += ["", ADDED_HEADING, ""]
    else:
        while lines and lines[-1] == "":
            lines.pop()
    for block in blocks:
        lines += block
    return "\n".join(lines) + "\n", moved, missing


def _due(conn: sqlite3.Connection) -> Dict[str, List[sqlite3.Row]]:
    """Note file -> its shown rows of saved papers not yet moved. Only a Zotero save counts: a calibration tick
    says he would read it, not that it is in the library."""
    rows = conn.execute("SELECT s.rowid, s.cand_id, s.doi, s.note_file FROM shown s JOIN labels l USING (cand_id) "
                        "WHERE l.label = ? AND l.source = ? AND s.moved IS NULL AND s.doi IS NOT NULL "
                        "AND s.note_file IS NOT NULL", (POS, SAVE)).fetchall()
    out: Dict[str, List[sqlite3.Row]] = {}
    for r in rows:
        out.setdefault(r["note_file"], []).append(r)
    return out


def update_past_notes(conn: sqlite3.Connection, vault_root: Path, added: Mapping[str, Optional[date]],
                      today: date) -> MoveStats:
    """`added`: library DOI -> the day its Zotero item was added (labels.added_by_key); today when unknown."""
    stats = MoveStats()
    marks: List[Tuple[str, int]] = []
    for rel, rows in sorted(_due(conn).items()):
        path = vault_root / rel
        if Path(rel).name.startswith(TRIAL_PREFIX):
            continue
        saves = sorted(((r["doi"], added.get(r["doi"]) or today) for r in rows), key=lambda s: (s[1], s[0]))
        by_doi = {r["doi"]: int(r["rowid"]) for r in rows}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = None
        new, moved, missing = move_items(text, saves) if text is not None else ("", [], [d for d, _ in saves])
        if moved:
            write_atomic(path, new)
            stats.notes_changed.append(rel)
            stats.moved += len(moved)
        day_of = dict(saves)
        marks += [(day_of[d].isoformat(), by_doi[d]) for d in moved]
        marks += [(MISSING, by_doi[d]) for d in missing]
        stats.missing += [(rel, d) for d in missing]
    conn.executemany("UPDATE shown SET moved = ? WHERE rowid = ?", marks)
    conn.commit()
    return stats
