"""The one-time pass that gives the papers already listed in hub notes a tick box: `discovery backlog notes
--add-boxes [-n]`, and the same for `backfill notes`.

A line gets a box when it starts with `- `, has no box, carries a paper's hidden tag and stands above `## Added to
library`. Only its `- ` becomes `- [ ] `, so words added to the line stay. A line whose bullet or tag was taken off is
left as it is, and counted where the paper's DOI link still names it. The opening text's old sentence on how to save
is replaced where it stands unchanged. Nothing else in a note changes, so a second pass changes nothing.

Every note to change is copied to `<data_dir>/discovery/note-backups/<UTC time>/` before the first is written.
"""

import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from ...config import Config
from ...console import cut
from ..adds.ticks import HAS_BOX, tagged_paper
from ..hub_notes import hub_notes
from ..note import write_atomic
from ..pastnotes import ADDED_HEADING
from .notes import HOW, KINDS

OLD_HOW = ("Click a DOI link and save with the Zotero Connector; saved papers move to Added to library on the next "
           "run.")


class Boxed(NamedTuple):
    text: str
    boxes: int              # lines given a box
    opening: bool           # the old sentence was replaced
    left: int               # lines of listed papers left without a box, their bullet or tag gone


def add_boxes(text: str, listed: Set[str]) -> Boxed:
    """The note's text with its boxes. `listed`: the DOIs (lower case) zotwise listed in this note."""
    lines = text.split("\n")
    end = next((i for i, line in enumerate(lines) if line.rstrip() == ADDED_HEADING), len(lines))
    first = next((i for i, line in enumerate(lines) if line.startswith("## ")), len(lines))
    boxes, opening = 0, False
    told: Set[str] = set()                  # papers a tagged list line still stands for
    bare: Set[str] = set()                  # papers named by a line that is no longer one
    for i, line in enumerate(lines[:end]):
        # The link as zotwise writes it, closing bracket included: a DOI can hold brackets of its own.
        low = line.lower()
        dois = {d for d in listed if f"](https://doi.org/{d})" in low} if "](https://doi.org/" in low else set()
        if i < first and OLD_HOW in line:
            lines[i] = line.replace(OLD_HOW, HOW)
            opening = True
        elif HAS_BOX.match(line):
            told |= dois
        elif line.startswith("- ") and tagged_paper(line) is not None:
            lines[i] = "- [ ] " + line[2:]
            boxes += 1
            told |= dois
        else:
            bare |= dois
    return Boxed("\n".join(lines), boxes, opening, len(bare - told))


@dataclass
class Pass:
    notes: List[Tuple[str, int, int]] = field(default_factory=list)      # (note, boxes, lines left)
    openings: int = 0
    changed: int = 0
    backup: Optional[Path] = None
    dry_run: bool = False
    title: str = ""

    def lines(self) -> List[str]:
        boxes, left = sum(n for _, n, _ in self.notes), sum(n for _, _, n in self.notes)
        would = "would get" if self.dry_run else "got"
        rows = [f"  {name}: {n} {'box' if n == 1 else 'boxes'}" + (f", {gone} left without one" if gone else "")
                for name, n, gone in self.notes if n or gone]
        # The dry run is there to be read note by note; the real pass's full list is in the run log.
        out = rows if self.dry_run else cut(rows)
        out.append(f"{self.title} notes: {boxes} {'paper' if boxes == 1 else 'papers'} {would} a box, in "
                   f"{self.changed} of {len(self.notes)} notes; "
                   f"opening text {'to update' if self.dry_run else 'updated'} in {self.openings}")
        if left:
            out.append(f"  {left} listed {'papers have' if left != 1 else 'paper has'} no box because the line's bullet or "
                       "hidden tag was taken off; those lines are left as they are")
        if self.backup is not None:
            out.append(f"  copies of the notes as they were: {self.backup}")
        return out


def _listed(conn: Optional[sqlite3.Connection]) -> Dict[str, Set[str]]:
    """Note file (vault-relative) -> the DOIs listed in it."""
    out: Dict[str, Set[str]] = {}
    if conn is None:
        return out
    for doi, rel in conn.execute("SELECT doi, note_file FROM shown WHERE doi IS NOT NULL AND note_file IS NOT NULL"):
        out.setdefault(str(rel), set()).add(str(doi).lower())
    return out


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")        # line ends as they are, unlike read_text


def box_pass(cfg: Config, conn: Optional[sqlite3.Connection], source: str, now: datetime, dry_run: bool) -> Pass:
    """Runs the pass over one source's hub notes; a dry run counts and writes nothing."""
    kind = KINDS[source]
    root = cfg.vault_root / cfg.discovery_dir
    listed = _listed(conn)
    result = Pass(dry_run=dry_run, title=kind.title)
    due: List[Tuple[Path, Set[str]]] = []
    for path in hub_notes(root, (kind.folder,)):
        dois = listed.get(str(PurePosixPath(cfg.discovery_dir) / kind.folder / path.name), set())
        text = _read(path)
        got = add_boxes(text, dois)
        result.notes.append((path.stem, got.boxes, got.left))
        result.openings += got.opening
        if got.text != text:
            due.append((path, dois))
    result.changed = len(due)
    if dry_run or not due:
        return result
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    result.backup = cfg.data_dir / "discovery" / "note-backups" / stamp
    folder = result.backup / kind.folder
    folder.mkdir(parents=True, exist_ok=False)       # never over an earlier copy
    for path, _ in due:
        shutil.copy2(path, folder / path.name)
    for path, dois in due:
        # Read again: the note may have been edited in Obsidian while the others were copied.
        write_atomic(path, add_boxes(_read(path), dois).text)
    return result


__all__ = ["Boxed", "OLD_HOW", "Pass", "add_boxes", "box_pass"]
