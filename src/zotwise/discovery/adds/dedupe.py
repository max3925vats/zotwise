"""Is a ticked paper in Zotero already? Checked against the inventory just read from Zotero.

The same paper: the same DOI; or, failing that, the same normalised title and first author surname (the store's
title key); or its preprint or published twin: the paper's preprint DOI is in the library, or the paper is a
preprint whose published version (a candidate naming it as its preprint) is in the library.
"""

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Mapping, Optional

from ..store import normalize_doi, title_key


@dataclass
class Library:
    """The library's item keys by DOI and by title key."""

    by_doi: Dict[str, str] = field(default_factory=dict)
    by_key: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, items: Iterable[Mapping[str, Any]]) -> "Library":
        out = cls()
        for item in items:
            key = str(item.get("item_key") or "")
            if not key:
                continue
            doi = normalize_doi(item.get("doi"))
            if doi:
                out.by_doi.setdefault(doi, key)
            tkey = title_key(item.get("title"), (item.get("first_author") or {}).get("last"))
            if tkey:
                out.by_key.setdefault(tkey, key)
        return out

    def add(self, doi: Optional[str], tkey: Optional[str], item_key: str) -> None:
        """Counts an item just created, so a second tick of the same paper in this pass finds it."""
        if doi:
            self.by_doi.setdefault(doi, item_key)
        if tkey:
            self.by_key.setdefault(tkey, item_key)


def existing_key(conn: sqlite3.Connection, row: sqlite3.Row, library: Library) -> Optional[str]:
    """The Zotero item key of the paper (or its twin) when the library has it; None otherwise."""
    doi = row["doi"]
    if doi and doi in library.by_doi:
        return library.by_doi[doi]
    if row["title_key"] and row["title_key"] in library.by_key:
        return library.by_key[row["title_key"]]
    if row["preprint_doi"] and row["preprint_doi"] in library.by_doi:
        return library.by_doi[row["preprint_doi"]]
    if doi:
        for (published,) in conn.execute("SELECT doi FROM candidates WHERE preprint_doi = ? AND doi IS NOT NULL",
                                          (doi,)):
            if published in library.by_doi:
                return library.by_doi[published]
    return None


__all__ = ["Library", "existing_key"]
