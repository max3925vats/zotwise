"""Find paper notes by frontmatter `zotero_key` and rename them to their wanted names.

A rename is os.rename: every byte of the note is kept, and pass B then splices only
its machine blocks. Nothing here deletes a note. The safety rules each fail the
whole pass, naming the file, before anything moves.
"""

import logging
import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ruamel.yaml import YAML

from .errors import RenderError
from .frontmatter import load_roundtrip
from .identity import fold
from .note_io import read_note, split_frontmatter

logger = logging.getLogger(__name__)
RENAMING = ".renaming"   # the temporary name of a note between the two rename phases


class _Unparseable(Exception):
    """A note whose frontmatter cannot be read; the pass must not guess at its key."""


def frontmatter_data(text: str) -> Any:
    """Safe-load frontmatter text; raises _Unparseable on any YAML error."""
    try:
        return YAML(typ="safe", pure=True).load(text)
    except Exception as exc:  # ruamel raises several unrelated error types
        raise _Unparseable(str(exc).splitlines()[0] if str(exc) else type(exc).__name__) from None


def _frontmatter(note: Path) -> Optional[Tuple[str, Any]]:
    """The note's frontmatter text and its round-trip parse (a mapping); None when the file has none
    (a note of your own with no `---` first line). A first line of `---` commits the file to
    frontmatter. Parsed in round-trip mode, the form pass B's merge edits, so a note is parsed once
    per run (audit S-3).

    Raises:
        _Unparseable: An unclosed fence, a YAML error, a non-mapping, or bytes that are not UTF-8.
    """
    try:
        content = read_note(note)
    except UnicodeDecodeError:
        raise _Unparseable("not UTF-8") from None
    if content.split("\n", 1)[0].strip() != "---":
        return None
    try:
        text, _ = split_frontmatter(content, note)
    except RenderError as exc:
        raise _Unparseable(str(exc)) from None
    try:
        data = load_roundtrip(text)
    except Exception as exc:  # ruamel raises several unrelated error types
        raise _Unparseable(str(exc).splitlines()[0] if str(exc) else type(exc).__name__) from None
    if data is None:
        data = load_roundtrip("")
    if not isinstance(data, dict):
        raise _Unparseable("frontmatter is not a mapping")
    return text, data


def note_key(frontmatter: str) -> Optional[str]:
    """`zotero_key` from a note's frontmatter text; None when absent or unreadable."""
    try:
        data = frontmatter_data(frontmatter)
    except _Unparseable:
        return None
    key = data.get("zotero_key") if isinstance(data, dict) else None
    return str(key) if key else None


@dataclass(frozen=True)
class NoteScan:
    """What PAPER_DIR holds: the keyed notes, and every name at its top level."""

    notes: Dict[str, Path]          # item key -> note, a leftover `.renaming` file included
    leftovers: Set[str]             # item keys whose note is a leftover `.renaming` file
    names: List[str]                # every entry at the top level, for "is this path taken"
    # item key -> (frontmatter text, round-trip parse), handed to pass B's merge so it parses nothing again
    loaded: Dict[str, Tuple[str, Any]] = field(default_factory=dict)


def _subfolder_keys(notes_dir: Path) -> List[str]:
    """Keyed notes below the top level (PAPER_DIR is flat)."""
    found = []
    for root, dirs, files in os.walk(notes_dir):
        if Path(root) == notes_dir:
            continue
        dirs.sort()
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            path = Path(root) / name
            try:
                got = _frontmatter(path)
            except _Unparseable:
                continue   # the rule is about keyed notes; an unreadable file there claims no key
            if got and got[1].get("zotero_key"):
                found.append(path.relative_to(notes_dir).as_posix())
    return found


def find_notes(notes_dir: Path) -> NoteScan:
    """Every keyed note in notes_dir, checked against the safety rules.

    Raises:
        RenderError: (whole pass, naming the files) a keyed note in a subfolder, a note whose
            frontmatter does not parse, a leftover `.renaming` file without a key, two notes
            with one key, or a note rendered before item-key names that still has `citekey` and no
            `zotero_key` (run `zotwise migrate-keys`).
    """
    if not notes_dir.is_dir():
        return NoteScan({}, set(), [])
    names = sorted(os.listdir(notes_dir))
    found: Dict[str, List[Path]] = {}
    loaded: Dict[str, Tuple[str, Any]] = {}
    unmigrated: List[str] = []
    problems: List[str] = [f"{rel}: a keyed note in a subfolder, move it back to the top level"
                           for rel in _subfolder_keys(notes_dir)]
    leftovers: Set[str] = set()
    for name in names:
        note = notes_dir / name
        leftover = name.startswith(".") and name.endswith(".md" + RENAMING)
        if not (name.endswith(".md") or leftover) or not note.is_file():
            continue
        try:
            parsed = _frontmatter(note)
        except _Unparseable as exc:
            problems.append(f"{name}: frontmatter does not parse ({exc})")
            continue
        data = parsed[1] if parsed else {}
        key = data.get("zotero_key")
        # A key exists only when parsed is not None; the second test says so to the type checker.
        if key and parsed is not None:
            found.setdefault(str(key), []).append(note)
            loaded[str(key)] = parsed
            if leftover:
                leftovers.add(str(key))
        elif leftover:
            problems.append(f"{name}: left by an interrupted rename and carries no zotero_key")
        elif data and "citekey" in data:
            unmigrated.append(name)
    if problems:
        raise RenderError("pass B: fix by hand, nothing was written: " + "; ".join(problems))
    dupes = {k: [p.name for p in ps] for k, ps in found.items() if len(ps) > 1}
    if dupes:
        raise RenderError("pass B: notes share a zotero_key, fix by hand: "
                          + "; ".join(f"{k}: {', '.join(names)}" for k, names in sorted(dupes.items())))
    if unmigrated:
        raise RenderError(f"pass B: {len(unmigrated)} note(s) have a citekey and no zotero_key, "
                          f"run `zotwise migrate-keys` first: {', '.join(unmigrated[:5])}")
    return NoteScan({k: ps[0] for k, ps in found.items()}, leftovers, names, loaded)


@dataclass
class RenamePlan:
    moves: List[Tuple[str, Path, Path]] = field(default_factory=list)   # (item key, from, to)
    blocked: Dict[str, str] = field(default_factory=dict)               # item key -> reason


def plan_renames(wanted: Dict[str, Path], scan: NoteScan) -> RenamePlan:
    """Moves that bring every found note to its wanted path, with blocks settled first.

    A paper is blocked when its wanted path is taken by anything that is not its own note and
    is not itself moving away. A blocked note stays where it is, so its path is not vacated, which
    can block another paper in turn: the loop runs until nothing new is blocked. Names compare
    under NFC and casefold, so a case-only or NFD-only change is a move of the same file.

    Raises:
        RenderError: A leftover `.renaming` note cannot be finished (its target is taken, or its
            paper is not in this corpus); the whole pass fails.
    """
    present = {fold(n): n for n in scan.names}
    owner = {fold(p.name): k for k, p in scan.notes.items()}
    blocked: Dict[str, str] = {}
    by_target: Dict[str, List[str]] = defaultdict(list)
    for key, dst in wanted.items():
        by_target[fold(dst.name)].append(key)
    for keys in by_target.values():
        for key in keys if len(keys) > 1 else []:
            blocked[key] = f"{wanted[key].name} is wanted by {len(keys)} papers: {', '.join(sorted(keys))}"

    def moves_away(key: str) -> bool:
        src = scan.notes.get(key)
        return src is not None and key in wanted and src.name != wanted[key].name

    changed = True
    while changed:
        changed = False
        vacated = {fold(scan.notes[k].name) for k in wanted if k not in blocked and moves_away(k)}
        for key, dst in sorted(wanted.items()):
            target = fold(dst.name)
            if key in blocked or target not in present or owner.get(target) == key or target in vacated:
                continue
            other = owner.get(target)
            blocked[key] = (f"{present[target]} already exists and belongs to "
                            f"{'zotero_key ' + other if other else 'no paper'}")
            changed = True
    stuck = [f"{scan.notes[k].name} ({blocked[k]})" for k in sorted(scan.leftovers) if k in blocked]
    stuck += [f"{scan.notes[k].name} (its paper {k} is not in this corpus)"
              for k in sorted(scan.leftovers) if k not in wanted]
    if stuck:
        raise RenderError("pass B: an interrupted rename cannot be finished, fix by hand: " + "; ".join(stuck))
    moves = [(k, scan.notes[k], wanted[k]) for k in sorted(wanted) if k not in blocked and moves_away(k)]
    return RenamePlan(moves, blocked)


def apply_renames(moves: List[Tuple[str, Path, Path]]) -> Dict[str, str]:
    """Two steps through temporary names, so a chain or a swap of names cannot clobber a note.

    No rename lands on an existing path: the plan rules that out, and the second step checks it
    again against the folder as it then stands. Returns item key -> reason for any move refused
    there; that note is put back, or left as its `.renaming` file for the next pass to finish.
    """
    staged = []
    for key, src, dst in moves:
        tmp = src if src.name.endswith(RENAMING) else src.with_name(f".{src.name}{RENAMING}")
        if tmp != src:
            os.rename(src, tmp)
        staged.append((key, tmp, src, dst))
    refused: Dict[str, str] = {}
    here = {fold(n) for n in os.listdir(staged[0][3].parent)} if staged else set()
    for key, tmp, src, dst in staged:
        if fold(dst.name) in here:
            refused[key] = f"{dst.name} appeared during the rename"
            if tmp != src and fold(src.name) not in here:
                os.rename(tmp, src)
                here.add(fold(src.name))
            logger.error("note-rename refused %s -> %s: target exists", src.name, dst.name)
            continue
        os.rename(tmp, dst)
        here.add(fold(dst.name))
        logger.info("note-rename %s -> %s", src.name, dst.name)
    return refused
