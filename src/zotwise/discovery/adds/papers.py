"""Which stored paper a note's line means: the number in its hidden tag, checked against its DOI link.

A tag can outlive its paper. When a preprint is merged into its published version its row goes, and SQLite may give
the freed number to a new paper, while a line written before still carries it. So a line with both a tag and
zotwise's own DOI link is read by both:
- the tag's paper, when the link is its DOI or its preprint's, or when the line has no link;
- otherwise the one stored paper with that DOI; else the one whose preprint has it; else the one recorded as shown
  in that note under that DOI (a published version keeps the DOI of one preprint only, its first);
- otherwise none. Two matches at a step are none too: a guess could add the wrong paper to Zotero.

The store is read once, at the first line, however many lines are asked about.
"""

import sqlite3
import unicodedata
from typing import Dict, Optional, Set, Tuple

from ..store import normalize_doi
from .ticks import line_dois


def _note_key(note: str) -> str:
    # The file system may hand a name back with its accents composed otherwise than they were stored.
    return unicodedata.normalize("NFC", note)


class Papers:
    """The store's papers by number, DOI, preprint DOI and the notes that listed them."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._loaded = False
        self._own: Dict[int, Tuple[Optional[str], Optional[str]]] = {}
        self._by_doi: Dict[str, Set[int]] = {}
        self._by_preprint: Dict[str, Set[int]] = {}
        self._shown: Dict[Tuple[str, str], Set[int]] = {}

    def _load(self) -> None:
        self._loaded = True
        for cid, doi, preprint in self._conn.execute("SELECT cand_id, doi, preprint_doi FROM candidates"):
            own = (normalize_doi(doi), normalize_doi(preprint))
            self._own[int(cid)] = own
            for value, index in zip(own, (self._by_doi, self._by_preprint)):
                if value:
                    index.setdefault(value, set()).add(int(cid))
        try:
            rows = self._conn.execute("SELECT cand_id, doi, note_file FROM shown WHERE doi IS NOT NULL AND "
                                      "note_file IS NOT NULL").fetchall()
        except sqlite3.OperationalError:
            rows = []           # a store opened read-only from before those columns
        for cid, doi, note in rows:
            key = normalize_doi(doi)
            if key and int(cid) in self._own:
                self._shown.setdefault((_note_key(note), key), set()).add(int(cid))

    def find(self, tag: int, line: str, note: str) -> Optional[int]:
        """The number of the stored paper `line` of `note` (its path from the vault root) means; None when none, or
        more than one, does."""
        if not self._loaded:
            self._load()
        dois = line_dois(line)
        own = self._own.get(tag)
        if own is not None and (not dois or own[0] in dois or own[1] in dois):
            return tag
        where = _note_key(note)
        for matches in ([self._by_doi.get(d) for d in dois], [self._by_preprint.get(d) for d in dois],
                        [self._shown.get((where, d)) for d in dois]):
            found = {cid for some in matches if some for cid in some}
            if found:
                return found.pop() if len(found) == 1 else None
        return None


__all__ = ["Papers"]
