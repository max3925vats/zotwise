"""Build inventory.json: every top-level regular item, its attachment children, and the collection tree.

Item records carry what the notes' bibliographic fields and the ingest state need:
creators with first and last names, the raw date, venue fields, tags, date added and
collection keys. Trashed items are excluded by the API itself (no includeTrashed parameter is sent),
and any record carrying data.deleted is dropped as a second guard.
"""

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..console import tracked
from .api import Fetch, InventoryUnstable, fetch_all
from .files import attachment_record

logger = logging.getLogger(__name__)
SKIP_TYPES = ("note", "attachment", "annotation")
DOI_PREFIX = re.compile(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
EXTRA_DOI = re.compile(r"^DOI:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
YEAR = re.compile(r"\b(\d{4})\b")


def normalize_doi(doi: Optional[str]) -> Optional[str]:
    """Lowercase, no resolver prefix. None for an empty value."""
    if not doi or not doi.strip():
        return None
    return DOI_PREFIX.sub("", doi.strip()).lower() or None


def _creator(c: Dict[str, Any]) -> Dict[str, Any]:
    """One creator. A single-field name (an institution) has no first name; its name is the last."""
    if "name" in c:
        return {"type": c.get("creatorType"), "name": c["name"], "first": "", "last": c["name"]}
    return {"type": c.get("creatorType"), "name": _creator_name(c),
            "first": c.get("firstName", ""), "last": c.get("lastName", "")}


def _creator_name(c: Dict[str, Any]) -> str:
    if "name" in c:
        return c["name"]
    return ", ".join(x for x in (c.get("lastName", ""), c.get("firstName", "")) if x)


def _first_author(creators: List[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """First creator of type author, else the first creator of any type."""
    authors = [c for c in creators if c.get("creatorType") == "author"] or creators
    if not authors:
        return None
    c = authors[0]
    return {"last": c.get("lastName", c.get("name", "")), "first": c.get("firstName", ""),
            "creator_type": c.get("creatorType", "")}


def _year(item: Dict[str, Any]) -> Optional[int]:
    """meta.parsedDate is Zotero's own parse of the date field; fall back to a 4-digit run."""
    parsed = item.get("meta", {}).get("parsedDate") or item["data"].get("date") or ""
    m = YEAR.search(parsed)
    return int(m.group(1)) if m else None


def _doi(data: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """The DOI field, or a 'DOI:' line in Extra for item types without a DOI field."""
    if data.get("DOI"):
        return {"doi": normalize_doi(data["DOI"]), "doi_source": "DOI"}
    m = EXTRA_DOI.search(data.get("extra") or "")
    if m:
        return {"doi": normalize_doi(m.group(1)), "doi_source": "extra"}
    return {"doi": None, "doi_source": None}


def item_record(item: Dict[str, Any], attachments: List[Dict[str, Any]]) -> Dict[str, Any]:
    data = item["data"]
    creators = data.get("creators", [])
    return {
        "item_key": item["key"],
        "version": item.get("version", data.get("version")),
        "item_type": data["itemType"],
        "title": data.get("title", ""),
        "first_author": _first_author(creators),
        "creators": [_creator(c) for c in creators],
        "date": data.get("date", ""),
        "year": _year(item),
        **_doi(data),
        # Venue sources by item type; kept raw, the renderer picks one.
        "publication_title": data.get("publicationTitle"),
        "book_title": data.get("bookTitle"),
        "proceedings_title": data.get("proceedingsTitle"),
        "institution": data.get("institution"),
        "tags": [t["tag"] for t in data.get("tags", [])],
        # The ask tool `unextracted` searches it; Zotero sends "" for an empty field, kept as None.
        "abstract": data.get("abstractNote") or None,
        "collections": sorted(data.get("collections", [])),
        "date_added": data.get("dateAdded"),
        "date_modified": data.get("dateModified"),
        "attachments": attachments,
    }


def collection_record(col: Dict[str, Any]) -> Dict[str, Any]:
    # The API sends parentCollection: false for a top-level collection.
    return {"key": col["key"], "name": col["data"]["name"],
            "parent_key": col["data"].get("parentCollection") or None}


def library_version(versions: List[int]) -> Optional[int]:
    """The newest library version seen during the read."""
    return max(versions) if versions else None


def _read(fetch: Fetch, base: str, page_size: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]],
                                                            List[Dict[str, Any]], List[int]]:
    """One full read of the three lists, refused when the library version moved during it."""
    top, top_versions = fetch_all(fetch, base, "items/top", page_size)
    atts, att_versions = fetch_all(fetch, base, "items?itemType=attachment", page_size)
    cols, col_versions = fetch_all(fetch, base, "collections", page_size)
    versions = top_versions + att_versions + col_versions
    if len(set(versions)) > 1:
        raise InventoryUnstable(f"the library changed while it was read (versions {sorted(set(versions))})")
    return top, atts, cols, versions


def previous_attachments(path: Path) -> Dict[str, Dict[str, Any]]:
    """Attachment key -> record from the last inventory.json, for hash reuse; empty when unreadable."""
    try:
        inventory = json.loads(path.read_text(encoding="utf-8"))
        return {a["attachment_key"]: a for i in inventory.get("items") or [] for a in i.get("attachments") or []}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def build_inventory(fetch: Fetch, base: str, zotero_dir: Path, page_size: int,
                    previous: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Read the library through the API and check every attachment file on disk.

    A read during which the library changed, or whose counts disagree with Total-Results, is read
    again once; a second such read raises InventoryUnstable and nothing is written. `previous`
    (attachment key -> last record) lets unchanged PDFs keep their hash.
    """
    run_time = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        top, atts, cols, versions = _read(fetch, base, page_size)
    except InventoryUnstable as exc:
        logger.warning("zotero-inventory read again once: %s", exc)
        top, atts, cols, versions = _read(fetch, base, page_size)
    previous = previous or {}
    children: Dict[str, List[Dict[str, Any]]] = {}
    for att in atts:
        parent = att["data"].get("parentItem")
        if parent and not att["data"].get("deleted"):
            children.setdefault(parent, []).append(att)
    items = []
    for item in tracked(top, "items"):
        if item["data"]["itemType"] in SKIP_TYPES or item["data"].get("deleted"):
            continue
        kids = sorted(children.get(item["key"], []), key=lambda a: a["key"])
        items.append(item_record(item, [attachment_record(a, zotero_dir, previous.get(a["key"])) for a in kids]))
    return {
        "library_version": library_version(versions),
        # One value: the read saw one library version throughout (a moving library is refused above).
        "library_versions_seen": sorted(set(versions)),
        "run_time": run_time,
        "api_base": base,
        "zotero_data_dir": str(zotero_dir),
        "top_level_records_from_api": len(top),
        "items": sorted(items, key=lambda r: r["item_key"]),
        "collections": sorted((collection_record(c) for c in cols if not c["data"].get("deleted")),
                              key=lambda c: c["key"]),
    }
