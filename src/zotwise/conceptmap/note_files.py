"""Writing the map's index notes into the vault's map folder.

Each note is found again by its `map_id` frontmatter key, so a renamed group renames its note in place, keeping
every byte the user wrote outside the machine block. A note whose group or area is gone is deleted when the user
never touched it and moved to `_orphaned/` inside the map folder when they did. A note without `map_id` is the
user's own: never touched. Only the top of the map folder is read; `_orphaned/` is never written into twice.
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from ruamel.yaml import YAML

from ..render.errors import RenderError
from ..render.frontmatter import merge
from ..render.identity import fold
from ..render.note_io import (begin, check_generated, end, find_markers, parse, read_note, splice,
                              split_frontmatter, write_if_changed)
from ..render.paths import ORPHAN_DIR
from .notes import MapNote

logger = logging.getLogger(__name__)

BLOCK = "map"
IDS = (BLOCK,)
NOTE_TYPE = "concept-map"
TAG_PREFIX = "concept-map/"
PERSIST = "<!-- PERSIST:BEGIN -->\n## Notes\n\n<!-- PERSIST:END -->"
KEYS = ("type", "map_id", "tags")


@dataclass
class MapNotesReport:
    written: List[str] = field(default_factory=list)
    renamed: List[str] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    parked: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    total: int = 0

    def line(self) -> str:
        return (f"{self.total} notes, {len(self.written)} written, {len(self.renamed)} renamed, "
                f"{len(self.deleted)} orphans deleted, {len(self.parked)} parked, {len(self.failed)} failed")


def _keys(note: MapNote) -> Dict[str, object]:
    kind = note.note_id.split("/", 1)[0]
    return {"type": NOTE_TYPE, "map_id": note.note_id, "tags": [f"{TAG_PREFIX}{kind}"]}


def fresh(note: MapNote) -> str:
    fm = merge(None, _keys(note), Path(f"{note.stem}.md"), TAG_PREFIX, ())
    return f"---\n{fm}---\n\n{begin(BLOCK)}\n{note.block}\n{end(BLOCK)}\n\n{PERSIST}\n"


def _map_id(text: str, path: Path) -> Optional[str]:
    try:
        fm, _ = split_frontmatter(text, path)
        data = YAML(typ="safe", pure=True).load(fm) or {}
    except Exception as exc:  # RenderError or one of ruamel's error types
        # Kept as the user's own, so a new note of the same name is refused; the warning says why.
        logger.warning("map note %s: unreadable frontmatter (%s), treated as not a map note and left alone",
                       path.name, exc)
        return None
    if not isinstance(data, dict) or data.get("type") != NOTE_TYPE:
        return None
    value = data.get("map_id")
    return value if isinstance(value, str) and value else None


def _untouched(text: str, path: Path) -> bool:
    """Nothing outside the machine block differs from a fresh note's, and the frontmatter is only ours."""
    try:
        parsed = parse(path, IDS, text=text)
        data = YAML(typ="safe", pure=True).load(parsed.frontmatter) or {}
    except Exception as exc:  # unreadable means touched: keep it
        logger.warning("map note %s: unreadable (%s), kept as edited by hand", path.name, exc)
        return False
    if not isinstance(data, dict) or set(data) - set(KEYS):
        return False
    probe = MapNote(str(data.get("map_id")), path.stem, "", "")
    ref = fresh(probe)
    ref_body = split_frontmatter(ref, path)[1]
    ref_spans = find_markers(ref_body, path, IDS)
    start, stop = parsed.spans[BLOCK]
    r_start, r_stop = ref_spans[BLOCK]
    same_outside = parsed.body[:start] + parsed.body[stop:] == ref_body[:r_start] + ref_body[r_stop:]
    return same_outside and split_frontmatter(ref, path)[0] == parsed.frontmatter


def write_notes(folder: Path, notes: List[MapNote], dry_run: bool = False) -> MapNotesReport:
    """Write every note into `folder`, renaming notes found by id, then handle orphans."""
    report = MapNotesReport(total=len(notes))
    folder_exists = folder.is_dir()
    texts: Dict[Path, str] = {}
    by_id: Dict[str, Path] = {}
    held: Dict[str, List[Path]] = {}
    if folder_exists:
        for path in sorted(folder.glob("*.md")):
            text = read_note(path)
            texts[path] = text
            note_id = _map_id(text, path)
            if note_id is not None:
                held.setdefault(note_id, []).append(path)
    # A map_id in two notes (a copied note, say): which one the user means is theirs to say, so neither is
    # written, renamed, parked or deleted until one of them goes.
    clashing = set()
    for note_id, paths in sorted(held.items()):
        if len(paths) == 1:
            by_id[note_id] = paths[0]
            continue
        clashing.add(note_id)
        files = " and ".join(p.name for p in paths)
        report.failed.append(f"{files}: one map_id {note_id}")
        logger.error("FAILED map notes %s share map_id %s: left alone; delete all but one, "
                     "or take map_id out of the others", files, note_id)
    wanted = {n.note_id for n in notes}
    # Orphans first, so a parked or deleted note frees its filename for a note that needs it.
    for note_id, path in sorted(by_id.items()):
        if note_id in wanted:
            continue
        if _untouched(texts[path], path):
            report.deleted.append(path.name)
            if not dry_run:
                path.unlink()
        else:
            dest = folder / ORPHAN_DIR / path.name
            if dest.exists():
                report.failed.append(path.name)
                logger.warning("map-orphan-blocked %s: %s exists, left in place", path.name, dest)
                continue
            report.parked.append(path.name)
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.rename(path, dest)
        texts.pop(path, None)
    names = {fold(p.stem): p for p in texts}
    for note in notes:
        if note.note_id in clashing:
            continue
        target = folder / f"{note.stem}.md"
        old = by_id.get(note.note_id)
        if old is not None and old not in texts:
            old = None
        holder = names.get(fold(note.stem))
        if holder is not None and holder != old:
            report.failed.append(note.stem)
            logger.error("FAILED map note %s: %s is taken by another file", note.stem, holder.name)
            continue
        try:
            check_generated({BLOCK: note.block}, target)
            if old is None:
                content = fresh(note)
            else:
                parsed = parse(old, IDS, text=texts[old])
                fm = merge(parsed.frontmatter, _keys(note), old, TAG_PREFIX, ())
                content = splice(parsed, fm, {BLOCK: note.block}, old, PERSIST, BLOCK)
        except RenderError as exc:
            report.failed.append(note.stem)
            logger.error("FAILED map note %s: %s", note.stem, exc)
            continue
        if old is not None and old != target:
            report.renamed.append(f"{old.name} -> {target.name}")
            names.pop(fold(old.stem), None)
            if not dry_run:
                os.rename(old, target)
        names[fold(note.stem)] = target
        current = texts.get(old) if old is not None else None
        if dry_run:
            if current != content:
                report.written.append(note.stem)
        elif write_if_changed(target, content, current):
            report.written.append(note.stem)
    return report
