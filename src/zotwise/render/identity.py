"""Paper identity: the first author surname and note filenames.

The paper's identity is its Zotero item key, which is also the JSON's file stem.
Note filenames are computed corpus-wide in pass A, because collisions need every
paper's name; pass B and pass C read the emitted notenames.yaml.
"""

import logging
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .concepts import UNSAFE_CHARS

logger = logging.getLogger(__name__)

TITLE_WORDS = 5


def surname_of(author: object) -> str:
    """The surname of one author string, as written: text before the first comma, else the
    last whitespace token. The comma form covers "Pemblet, Orrin J.", which otherwise yields "J.".
    """
    # str() because a malformed pre-0.5.1 author item must reach the shape check, not crash here.
    text = str(author)
    if "," in text:
        surname = text.split(",", 1)[0].strip()
    else:
        tokens = text.split()
        surname = tokens[-1] if tokens else ""
    return surname or "Unknown"


def first_author_surname(record: dict) -> str:
    """The surname of bib.authors[0]; `Unknown` with no authors."""
    authors = (record.get("bib") or {}).get("authors") or []
    return surname_of(authors[0]) if authors else "Unknown"


@dataclass(frozen=True)
class NameInput:
    """What a note filename needs from one paper, already resolved Zotero first, JSON second."""

    item_key: str
    surnames: Tuple[str, ...]   # every author's surname, in order; empty when there are none
    year: Optional[int]
    title: str                  # HTML already stripped


def fold(name: str) -> str:
    """The form filenames compare in: NFC, then casefold. macOS treats the NFC and NFD
    spellings of a name as one file and ignores case, so two names equal here are one path."""
    return unicodedata.normalize("NFC", name).casefold()


def _safe(text: str) -> str:
    """Drop the forbidden filename characters; a filename cannot carry them."""
    return "".join(c for c in text if c not in UNSAFE_CHARS)


def base_name(p: NameInput) -> str:
    """`Surname - year`, `Surname and Surname - year` or `Surname et al. - year`."""
    year = str(p.year) if p.year is not None else "n.d."
    first, *rest = [_safe(s).strip() or "Unknown" for s in p.surnames] or ["Unknown"]
    if len(rest) == 1:
        return f"{first} and {rest[0]} - {year}"
    if len(rest) >= 2:
        return f"{first} et al. - {year}"
    return f"{first} - {year}"


def note_names(papers: List[NameInput]) -> Dict[str, str]:
    """Item key -> note filename (no `.md`), collisions resolved over the whole corpus.

    Every member of a set sharing a base name gets ` - <first five title words>`; members
    still colliding then also get ` (<item_key>)`. Compared under NFC and casefold (`fold`), since the
    vault sits on a case-insensitive filesystem.
    """
    names = {p.item_key: base_name(p) for p in papers}
    by_key = {p.item_key: p for p in papers}
    for keys in _groups(names).values():
        if len(keys) < 2:
            continue
        for key in keys:
            words = _safe(by_key[key].title).split()[:TITLE_WORDS]
            names[key] = f"{names[key]} - {' '.join(words)}" if words else names[key]
        logger.info("note-name collision: %s", [names[k] for k in keys])
    for keys in _groups(names).values():
        if len(keys) < 2:
            continue
        for key in keys:
            names[key] = f"{names[key]} ({key})"
    return dict(sorted(names.items()))


def _groups(names: Dict[str, str]) -> Dict[str, List[str]]:
    groups: Dict[str, List[str]] = defaultdict(list)
    for key in sorted(names):
        groups[fold(names[key])].append(key)
    return groups
