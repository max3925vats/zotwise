"""Zotero metadata as a render input: Zotero first, JSON second, and the mismatch check.

Pass A and pass B read data/zotero/inventory.json, a snapshot written by
`zotwise zotero inventory`; never the API. A note stays a pure function of
(JSON, index files, snapshot).
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .errors import RenderError
from .identity import first_author_surname, surname_of

Snapshot = Dict[str, Dict[str, Any]]

# Exactly these tags are stripped. Matching only them keeps a literal "<" in a title
# (a "p < 0.05" style comparison) from being eaten up to the next ">".
_HTML_TAG = re.compile(r"</?(?:i|b|sub|sup|span)\b[^>]*>", re.IGNORECASE)
_FILE_MODES = ("imported_file", "imported_url", "linked_file")


def strip_html(value: Optional[str]) -> str:
    """`F<sub>C</sub>` becomes `FC`: the tags go, their text stays."""
    return _HTML_TAG.sub("", value or "")


def load_snapshot(path: Path) -> Snapshot:
    """Item key -> inventory item record.

    Raises:
        RenderError: When the snapshot is missing, unreadable, or older than the creator name fields.
    """
    try:
        inventory = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RenderError(f"{path} missing: run `zotwise zotero inventory` first") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise RenderError(f"{path} unreadable: {exc}") from None
    # The collection tree arrived with the creator name fields; without it creators lack first and last names.
    if "collections" not in inventory:
        raise RenderError(f"{path} predates the current inventory fields: run `zotwise zotero inventory`")
    return {item["item_key"]: item for item in inventory["items"]}


@dataclass(frozen=True)
class PaperView:
    """What a paper note shows, after the Zotero first, JSON second rule."""

    item_key: str
    in_zotero: bool
    attachment_key: Optional[str]
    bib: Dict[str, Any]           # the JSON's bib with title/authors/year/venue/doi resolved
    surnames: Tuple[str, ...]     # author surnames for the note filename
    mismatch: Tuple[str, ...]     # fields that disagree, in the order title, first_author, year


def _authors(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [c for c in item.get("creators") or [] if c.get("type") == "author"]


def _venue(item: Dict[str, Any]) -> Optional[str]:
    if item.get("item_type") == "bookSection":
        return item.get("book_title")
    if item.get("item_type") == "report":
        return item.get("institution")
    if item.get("item_type") == "conferencePaper":
        return item.get("proceedings_title")
    return item.get("publication_title")


def _attachment_key(item: Dict[str, Any]) -> Optional[str]:
    """The item's one file-backed PDF; None when there is not exactly one."""
    pdfs = [a["attachment_key"] for a in item.get("attachments") or []
            if a.get("is_pdf") and a.get("link_mode") in _FILE_MODES]
    return pdfs[0] if len(pdfs) == 1 else None


def zotero_fields(item: Dict[str, Any]) -> Dict[str, Any]:
    """The five shown fields as Zotero has them; empty values are None so the JSON fills in."""
    authors = [" ".join(x for x in (c.get("first"), c.get("last")) if x) or c.get("name") or ""
               for c in _authors(item)]
    doi = item.get("doi") if item.get("doi_source") == "DOI" else None
    return {
        "title": strip_html(item.get("title")).strip() or None,
        "authors": [a for a in authors if a] or None,
        "year": item.get("year"),
        "venue": _venue(item) or None,
        "doi": doi or None,
    }


# Unicode major categories removed before comparing: separators (Z), punctuation (P), symbols (S).
_DROPPED = ("Z", "P", "S")


def normalize_for_compare(value: Optional[str]) -> str:
    """For the mismatch check: HTML stripped, NFKC, U+2212 to '-', casefold, then every Z, P and S character removed.

    Spacing around HTML tags and dash variants made cosmetic mismatches, so whitespace
    and symbols go entirely rather than being collapsed. Python's \\s set covers the
    control characters (tab, newline) that are category Cc, not Z, so they go too.
    """
    text = unicodedata.normalize("NFKC", strip_html(value)).replace("\u2212", "-").casefold()
    return "".join(ch for ch in text if not ch.isspace() and unicodedata.category(ch)[0] not in _DROPPED)


def _json_surname(record: Dict[str, Any]) -> Optional[str]:
    return first_author_surname(record) if (record.get("bib") or {}).get("authors") else None


def _as_int(value: Any) -> Optional[Any]:
    """An integer year, or the value itself when it is not one (so it compares unequal to any int)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return ("not an integer", str(value))


def mismatch(record: Dict[str, Any], item: Dict[str, Any]) -> Tuple[str, ...]:
    """Fields where Zotero and the JSON disagree. A side with no value is not a disagreement."""
    bib = record.get("bib") or {}
    out: List[str] = []
    z_title, j_title = strip_html(item.get("title")), bib.get("title")
    if z_title and j_title and normalize_for_compare(z_title) != normalize_for_compare(j_title):
        out.append("title")
    authors = _authors(item)
    z_last = authors[0].get("last") if authors else None
    j_last = _json_surname(record)
    if z_last and j_last and normalize_for_compare(z_last) != normalize_for_compare(j_last):
        out.append("first_author")
    z_year, j_year = item.get("year"), bib.get("year")
    if z_year is not None and j_year is not None and _as_int(z_year) != _as_int(j_year):
        # A year that is not an integer ("1999a") matches nothing, rather than stopping the pass.
        out.append("year")
    return tuple(out)


def paper_view(item_key: str, record: Dict[str, Any], snapshot: Snapshot) -> PaperView:
    """Resolve one paper against the snapshot. Absent from it (or trashed) means JSON alone."""
    bib = dict(record.get("bib") or {})
    item = snapshot.get(item_key)
    json_surnames = tuple(surname_of(a) for a in bib.get("authors") or [])
    if item is None:
        return PaperView(item_key, False, None, bib, json_surnames, ())
    for field, value in zotero_fields(item).items():
        if value is not None:
            bib[field] = value
    # Zotero's lastName for each author; the JSON's surnames when Zotero lists none.
    z_surnames = tuple(c.get("last") or c.get("name") or "Unknown" for c in _authors(item))
    return PaperView(
        item_key=item_key,
        in_zotero=True,
        attachment_key=_attachment_key(item),
        bib=bib,
        surnames=z_surnames or json_surnames,
        mismatch=mismatch(record, item),
    )
