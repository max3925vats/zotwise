"""Pass C orphans: hubs no live entry claims.

Untouched orphans are deleted, touched ones parked in HUB_DIR/_orphaned, never overwritten. The hub folder
and the sparse hub folder are one hub set: orphans are found in either and parked in the one
_orphaned folder.
"""

import logging
import os
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Set

from ruamel.yaml import YAML

from .concepts import ConceptIndex
from .errors import RenderError
from .frontmatter import merge
from .hub_render import HUB_IDS, HUB_KEYS, HUB_TAG_PREFIX, new_hub
from .identity import fold
from .note_io import ParsedNote, begin, end, find_markers, lines, parse, read_note, split_frontmatter
from .paths import DEFAULT_LAYOUT, ORPHAN_DIR, VaultLayout

logger = logging.getLogger("zotwise.render.hubs")
_HUB_MARKERS = (begin("hub"), end("hub"))


@dataclass
class HubReport:
    """What pass C did (or, under --dry-run, would do)."""

    written: List[str] = field(default_factory=list)      # new or changed hubs
    renamed: List[str] = field(default_factory=list)
    moved: List[str] = field(default_factory=list)        # across the sparse threshold, either way
    deleted: List[str] = field(default_factory=list)
    parked: List[str] = field(default_factory=list)
    blocked: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    foreign: List[str] = field(default_factory=list)      # hand-made notes in either hub folder, left alone
    see_also: List[str] = field(default_factory=list)
    shadowed: List[str] = field(default_factory=list)
    total: int = 0


def _outside(body: str, spans: Dict[str, Any]) -> str:
    start, stop = spans["hub"]
    return body[:start] + body[stop:]


_FRESH = split_frontmatter(new_hub("", ""), Path("fresh.md"))[1]
_FRESH_OUTSIDE = _outside(_FRESH, find_markers(_FRESH, Path("fresh.md"), HUB_IDS))


def is_untouched(parsed: ParsedNote) -> bool:
    """Untouched: nothing outside the hub block differs from a fresh hub, and no user frontmatter.

    A non-prefix tag counts as touched: a fresh hub never carries one, and deleting
    the file would lose it.
    """
    if _outside(parsed.body, parsed.spans) != _FRESH_OUTSIDE:
        return False
    try:
        data = YAML(typ="safe", pure=True).load(parsed.frontmatter) or {}
    except Exception:  # ruamel raises several unrelated error types; unreadable means touched
        return False
    if not isinstance(data, dict) or set(data) - set(HUB_KEYS):
        return False
    tags = data.get("tags") or []
    tags = [tags] if isinstance(tags, str) else tags
    if not all(str(t).startswith(HUB_TAG_PREFIX) for t in tags):
        return False
    # The text, not only the parsed keys, must be a fresh hub's, so a comment or a hand
    # reformatting counts as a touch. A fresh hub holding these same values writes exactly this.
    fresh = merge(None, {k: data[k] for k in HUB_KEYS if k in data}, Path("fresh.md"), HUB_TAG_PREFIX, ())
    return fresh == parsed.frontmatter


class HubTexts:
    """Each hub file's text, read once per pass C (audit S-3): matching, the foreign check, the orphan
    check and the render all read the same file."""

    def __init__(self) -> None:
        self._texts: Dict[Path, str] = {}

    def __call__(self, path: Path) -> str:
        if path not in self._texts:
            self._texts[path] = read_note(path)
        return self._texts[path]


def is_foreign(path: Path, read: Callable[[Path], str] = read_note) -> bool:
    """No `hub` marker line at all means a hand-made note, not a broken hub. A marker
    line reads exactly as one, surrounding whitespace ignored."""
    return not any(line.strip() in _HUB_MARKERS for line in lines(read(path)))


def _foreign(path: Path, report: "HubReport") -> None:
    # Skipped, never touched, and not a failure: failing would block every later run.
    report.foreign.append(path.name)
    logger.warning("hub-foreign %s: no hub block, left alone", path.name)


def hub_files(vault: Path, layout: VaultLayout = DEFAULT_LAYOUT) -> List[Path]:
    """The hub set, every .md at the top of the hub folder and of the sparse folder. Neither is
    recursed into, so _orphaned/ (and the sparse folder, when inside the hub folder) is listed once."""
    found: List[Path] = []
    for folder in layout.hub_folders:
        here = vault / folder
        if here.is_dir():
            found.extend(sorted(here.glob("*.md")))
    return found


def orphans(vault: Path, claimed: Set[Path], index: ConceptIndex, dry_run: bool, report: HubReport,
            read: Callable[[Path], str] = read_note, layout: VaultLayout = DEFAULT_LAYOUT) -> Set[str]:
    """Every hub file no live entry claimed. Runs before the writes, so a parked orphan
    frees its filename for a new hub of the same spelling. Returns the names freed (deleted or
    parked) as vault-relative paths, which under --dry-run are still on disk."""
    hub_dir = vault / layout.hub_dir
    freed: Set[str] = set()
    prefix = "dry-run " if dry_run else ""
    for path in hub_files(vault, layout):
        if path in claimed:
            continue
        if is_foreign(path, read):
            _foreign(path, report)
            continue
        try:
            parsed = parse(path, HUB_IDS, text=read(path))
        except RenderError as exc:
            # A broken hub fails the run and is left alone.
            report.failed.append(path.stem)
            logger.error("FAILED hub %s: left alone: %s", path.name, exc)
            continue
        if is_untouched(parsed):
            report.deleted.append(path.name)
            freed.add(path.relative_to(vault).as_posix())
            logger.info("%shub-orphan-deleted %s", prefix, path.name)
            if not dry_run:
                path.unlink()
            continue
        dest = hub_dir / ORPHAN_DIR / path.name
        if dest.exists():
            report.blocked.append(path.name)
            logger.warning("hub-orphan-blocked %s: %s already exists, left in place", path.name, dest)
            continue
        now = index.resolve(path.stem)
        # The report names the entry that now carries this name as an alias; an entry whose canonical is
        # this very name does not carry it as an alias (H9).
        alias_of = f" (now an alias of {now!r})" if now and fold(now) != fold(path.stem) else ""
        report.parked.append(path.name)
        freed.add(path.relative_to(vault).as_posix())
        logger.warning("%shub-orphaned %s%s", prefix, path.name, alias_of)
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(path, dest)
    return freed
