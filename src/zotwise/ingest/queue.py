"""Eligibility and queue order. Pure functions of the inventory,
the held set and the files under out/; no file is moved here."""

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..render.corpus import version_dirs
from ..zotero.files import FILE_MODES

ITEM_TYPES = ("journalArticle", "conferencePaper", "preprint", "report", "magazineArticle", "bookSection")
EXTRACT_TAG = "extract"

# Reasons a paper is not queued, in the order the rules are checked; the first that fails is recorded.
TYPE, NO_PDF, MULTIPLE_PDFS, PDF_MISSING, SHARED_PDF, HELD, WRONG_PDF, EXTRACTED = (
    "type", "no_pdf", "multiple_pdfs", "pdf_missing", "shared_pdf", "held", "wrong_pdf", "extracted")
REASONS = (TYPE, NO_PDF, MULTIPLE_PDFS, PDF_MISSING, SHARED_PDF, HELD, WRONG_PDF, EXTRACTED)


@dataclass(frozen=True)
class Candidate:
    """One inventory item with its eligibility decided."""

    item_key: str
    title: str
    date_added: Optional[str]
    pdf_path: Optional[str]
    sha256_zotero: Optional[str]      # the inventory's hash of the Zotero file
    attachment_key: Optional[str]
    mime_wrapped: bool
    reason: Optional[str]             # None when eligible
    invalid_json: bool = False        # a JSON at the current version that does not parse, or is unverified
    # The hash of the bytes a session reads (repaired when MIME-wrapped); None when
    # unknown (an inventory from before it, or a wrapper that cannot be repaired).
    sha256_read: Optional[str] = None


def read_hash(att: Dict[str, Any]) -> Optional[str]:
    """An attachment's `sha256_read`, its file hash when the inventory predates the field and it is not wrapped."""
    if att.get("sha256_read"):
        return att["sha256_read"]
    return att.get("sha256") if not att.get("mime_wrapped") else None


def file_pdfs(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """PDF attachments with a file behind them; linked_url PDFs are only web links."""
    return [a for a in item.get("attachments") or [] if a.get("is_pdf") and a.get("link_mode") in FILE_MODES]


def shared_hashes(items: Sequence[Dict[str, Any]]) -> Set[str]:
    """Hashes attached to more than one item (the shared-PDF hold). Both the Zotero file's hash and the hash
    of the bytes a session reads count: two MIME-wrapped files that
    differ only in their wrappers unwrap to one PDF, and a wrapped file may unwrap to another item's plain one."""
    owners: Dict[str, Set[str]] = defaultdict(set)
    for item in items:
        for att in item.get("attachments") or []:
            for sha in {att.get("sha256"), read_hash(att)} - {None}:
                owners[sha].add(item["item_key"])
    return {sha for sha, keys in owners.items() if len(keys) > 1}


def read_record(path: Path) -> Optional[Dict[str, Any]]:
    """The JSON object at path, or None when it is missing, does not parse, or is not an object.

    A list or string at the top level parses but is no record; counting it as valid would
    let it into the corpus as "extracted", so every caller treats it as invalid.
    """
    try:
        record = json.loads(path.read_bytes())
    except (ValueError, OSError):
        return None
    return record if isinstance(record, dict) else None


def json_state(path: Path) -> Tuple[bool, bool]:
    """(exists, valid) for the JSON at the current version."""
    if not path.exists():
        return False, False
    return True, read_record(path) is not None


def extracted_elsewhere(out_root: Path, current: str) -> Set[str]:
    """Keys with a valid JSON in a skill version folder other than the current one. Such a
    paper counts as extracted, so a new skill version re-queues nothing. These older
    JSONs have no `extractions` rows; the unverified-JSON rule is for the current version only."""
    keys: Set[str] = set()
    for folder in version_dirs(out_root):
        if folder.name == current:
            continue
        keys.update(p.stem for p in folder.glob("*.json") if p.stem not in keys and read_record(p) is not None)
    return keys


def extracted_keys(out_root: Path, current: str, verified: Set[str]) -> Set[str]:
    """Keys that count as extracted, from out/ and the verified set alone: a valid current-version
    JSON from a kept extraction, or a valid JSON at another skill version. For reports and `ingest status`,
    which list holds only for papers not extracted."""
    folder = out_root / current
    here = {p.stem for p in folder.glob("*.json") if p.stem in verified and read_record(p) is not None} \
        if folder.is_dir() else set()
    return here | extracted_elsewhere(out_root, current)


def decide(item: Dict[str, Any], shared: Set[str], held: Set[str], out_version_dir: Path,
           verified: Optional[Set[str]] = None, item_types: Sequence[str] = ITEM_TYPES,
           extract_tag: str = EXTRACT_TAG, elsewhere: Optional[Set[str]] = None,
           wrong_pdf: Optional[Dict[str, str]] = None) -> Candidate:
    """Apply the eligibility rules in order. `verified` holds the keys whose current-version JSON came
    from a kept extraction; any other JSON there is unverified, set aside and requeued like an
    invalid one. None skips that check (pure eligibility).
    `elsewhere` holds the keys with a valid JSON at another skill version (extracted_elsewhere): those
    are extracted too, even when their current-version JSON is set aside.
    `wrong_pdf` maps a key to the `sha256_read` its attachment gate hold was set on:
    the hold applies while the PDF is that one, so a fixed attachment clears it."""
    pdfs = file_pdfs(item)
    pdf = pdfs[0] if len(pdfs) == 1 else None
    reason: Optional[str] = None
    invalid = False
    # item_types and extract_tag are config.toml's; the defaults are the built-in eligible types and tag.
    if item.get("item_type") not in item_types and extract_tag not in (item.get("tags") or []):
        reason = TYPE
    elif not pdfs:
        reason = NO_PDF
    elif len(pdfs) > 1:
        reason = MULTIPLE_PDFS
    # Exactly one PDF from here on, so pdfs[0] is pdf (indexing pdfs keeps the type checker out of None).
    elif not pdfs[0].get("exists"):
        reason = PDF_MISSING
    elif {pdfs[0].get("sha256"), read_hash(pdfs[0])} & shared:
        reason = SHARED_PDF
    else:
        # An extracted paper is EXTRACTED whatever holds it carries; a hold
        # matters only for a paper not extracted. Checking HELD first listed five papers extracted with
        # claude-opus-5 as held for their earlier claude-opus-5-5 refusals.
        exists, parses = json_state(out_version_dir / f"{item['item_key']}.json")
        good = parses and (verified is None or item["item_key"] in verified)
        if (exists and good) or item["item_key"] in (elsewhere or set()):
            reason = EXTRACTED
        elif item["item_key"] in held:
            # A held paper's bad JSON stays where it is, as before: it is set aside once the hold is released.
            reason = HELD
        elif (wrong_pdf or {}).get(item["item_key"]) in {pdfs[0].get("sha256"), read_hash(pdfs[0])} - {None}:
            reason = WRONG_PDF
        invalid = exists and not good and reason != HELD
    return Candidate(
        item_key=item["item_key"], title=item.get("title") or "", date_added=item.get("date_added"),
        pdf_path=pdf.get("path") if pdf else None, sha256_zotero=pdf.get("sha256") if pdf else None,
        attachment_key=pdf.get("attachment_key") if pdf else None,
        mime_wrapped=bool(pdf.get("mime_wrapped")) if pdf else False, reason=reason, invalid_json=invalid,
        sha256_read=read_hash(pdf) if pdf else None)


def _ancestor_names(key: str, tree: Dict[str, Dict[str, Any]]) -> List[str]:
    """The collection's own name, then every parent's up to the root."""
    names, seen = [], set()
    cur: Optional[str] = key
    while cur in tree and cur not in seen:
        seen.add(cur)
        names.append(tree[cur]["name"])
        cur = tree[cur].get("parent_key")
    return names


def rank(item: Dict[str, Any], priority: Sequence[str], tree: Dict[str, Dict[str, Any]]) -> int:
    """Position of the earliest listed collection the item is in, a sub-collection counting
    for its parent; len(priority) when it is in none."""
    best = len(priority)
    for col in item.get("collections") or []:
        for name in _ancestor_names(col, tree):
            if name in priority:
                best = min(best, priority.index(name))
    return best


def order(eligible: List[Candidate], items: Dict[str, Dict[str, Any]], priority: Sequence[str],
          collections: List[Dict[str, Any]], explicit: Optional[Sequence[str]] = None) -> List[Candidate]:
    """Queue order. `explicit` (--items) restricts to those keys in the order given; otherwise
    priority rank, then date_added newest first, then item key so the order is total."""
    if explicit is not None:
        by_key = {c.item_key: c for c in eligible}
        return [by_key[k] for k in dict.fromkeys(explicit) if k in by_key]
    tree = {c["key"]: c for c in collections}
    # Newest first within a rank: sort ascending on the key, then on the inverted date.
    ranked = sorted(eligible, key=lambda c: c.item_key)
    ranked.sort(key=lambda c: c.date_added or "", reverse=True)
    ranked.sort(key=lambda c: rank(items[c.item_key], priority, tree))
    return ranked
