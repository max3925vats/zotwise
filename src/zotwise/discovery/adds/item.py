"""A ticked paper as a Zotero item, from what the candidates store holds and one Crossref lookup.

The store gives the type (from `work_type`), title, authors, venue, date, abstract, DOI and the other identifiers.
For a paper with a DOI, one Crossref `/works/{doi}` request adds volume, issue, pages, publisher and ISSN; when
Crossref fails or has no record the item is made from the store alone. A paper with no DOI links its arXiv or
PubMed page and carries the ID in Extra.

Only fields the item type has in Zotero are set (Zotero refuses an item with an unknown field). A field a type
lacks, such as DOI on a book chapter, goes in Extra as `DOI: ...`, Zotero's own convention.
"""

import json
import logging
import sqlite3
import urllib.parse
from typing import Any, Dict, List, Mapping, Optional

from ...net.http import Blocked, BudgetExhausted, JsonClient, NetworkError

logger = logging.getLogger(__name__)

JOURNAL, PREPRINT, CHAPTER, BOOK, CONFERENCE = "journalArticle", "preprint", "bookSection", "book", "conferencePaper"
# Work types as the feeds store them (Crossref, OpenAlex, Europe PMC, Semantic Scholar) -> Zotero item type.
TYPES = {"posted-content": PREPRINT, "preprint": PREPRINT, "book-chapter": CHAPTER, "book-section": CHAPTER,
         "book": BOOK, "monograph": BOOK, "edited-book": BOOK, "proceedings-article": CONFERENCE,
         "conference": CONFERENCE}
# Where the venue goes, and the fields each type has among those set here.
VENUE = {JOURNAL: "publicationTitle", PREPRINT: "repository", CHAPTER: "bookTitle", BOOK: "series",
         CONFERENCE: "proceedingsTitle"}
FIELDS = {
    JOURNAL: {"volume", "issue", "pages", "ISSN", "DOI"},
    PREPRINT: {"DOI", "archiveID"},
    CHAPTER: {"volume", "pages", "publisher", "ISBN"},
    BOOK: {"volume", "publisher", "ISBN"},
    CONFERENCE: {"volume", "pages", "publisher", "DOI", "ISBN"},
}
CROSSREF_WORK = "https://api.crossref.org/works/{doi}"


def item_type(work_type: Optional[str], is_preprint: Optional[int]) -> str:
    if is_preprint:
        return PREPRINT
    return TYPES.get((work_type or "").strip().lower(), JOURNAL)


def crossref_extra(client: Optional[JsonClient], doi: Optional[str]) -> Dict[str, str]:
    """Volume, issue, pages, publisher and ISSN from Crossref; empty when there is no DOI or Crossref fails."""
    if client is None or not doi:
        return {}
    try:
        # Quoted, slash kept: a DOI may hold `#`, `?`, `<` or `;`, which would cut or bend the URL path.
        answer = client.get(CROSSREF_WORK.format(doi=urllib.parse.quote(doi, safe="/")), {})
    except (NetworkError, Blocked, BudgetExhausted) as exc:
        logger.warning("Crossref lookup failed for %s, adding from the store alone: %s", doi, exc)
        return {}
    work = (answer or {}).get("message") or {}
    out = {"volume": work.get("volume"), "issue": work.get("issue"), "pages": work.get("page"),
           "publisher": work.get("publisher"), "ISSN": ", ".join(work.get("ISSN") or [])}
    return {k: str(v) for k, v in out.items() if v}


def _creators(authors_json: Optional[str]) -> List[Dict[str, str]]:
    out = []
    for a in json.loads(authors_json or "[]"):
        last = (a.get("family") or a.get("name") or "").strip()
        if last:
            out.append({"creatorType": "author", "lastName": last, "firstName": (a.get("given") or "").strip()})
    return out


def _url(row: Any) -> Optional[str]:
    if row["doi"]:
        return f"https://doi.org/{row['doi']}"
    if row["arxiv_id"]:
        return f"https://arxiv.org/abs/{row['arxiv_id']}"
    if row["pmid"]:
        return f"https://pubmed.ncbi.nlm.nih.gov/{row['pmid']}/"
    if row["pmcid"]:
        return f"https://pmc.ncbi.nlm.nih.gov/articles/{row['pmcid']}/"
    return None


def zotero_item(row: Any, extra: Mapping[str, str], collection: str) -> Dict[str, Any]:
    """The item to create, in `collection` (a collection key)."""
    kind = item_type(row["work_type"], row["is_preprint"])
    allowed = FIELDS[kind]
    fields: Dict[str, Any] = {"itemType": kind, "title": row["title"] or "", "creators": _creators(row["authors"]),
                              "abstractNote": row["abstract"] or "",
                              "date": row["pub_date"] or (str(row["year"]) if row["year"] else ""),
                              "url": _url(row) or "", "collections": [collection]}
    if row["venue"]:
        fields[VENUE[kind]] = row["venue"]
    notes: List[str] = []
    values = dict(extra)
    if row["doi"]:
        values["DOI"] = row["doi"]
    if row["isbn"]:
        values["ISBN"] = row["isbn"]
    if row["arxiv_id"]:
        values["archiveID"] = f"arXiv:{row['arxiv_id']}"
    for name, value in values.items():
        if name in allowed:
            fields[name] = value
        elif name in ("DOI", "ISBN"):
            notes.append(f"{name}: {value}")
    if row["arxiv_id"] and "archiveID" not in allowed:
        notes.append(f"arXiv: {row['arxiv_id']}")
    if row["pmid"]:
        notes.append(f"PMID: {row['pmid']}")
    if row["pmcid"]:
        notes.append(f"PMCID: {row['pmcid']}")
    if notes:
        fields["extra"] = "\n".join(notes)
    return fields


# What finds the paper again: a repository handle or an OpenAlex ID does not, and an item made without one of
# these is one Zotero cannot look up, fill in or find a PDF for.
IDENTIFIER_COLUMNS = ("doi", "arxiv_id", "pmid", "pmcid", "isbn")


def has_identifier(row: sqlite3.Row) -> bool:
    """Whether the store knows the paper by a DOI, arXiv ID, PMID, PMC ID or ISBN. A store from before the other
    identifiers were kept has only the DOI column, read alone."""
    have = set(row.keys())
    return any(row[c] and str(row[c]).strip() for c in IDENTIFIER_COLUMNS if c in have)


def candidate_row(conn: sqlite3.Connection, cand_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cand_id,)).fetchone()


__all__ = ["CROSSREF_WORK", "IDENTIFIER_COLUMNS", "candidate_row", "crossref_extra", "has_identifier", "item_type",
           "zotero_item"]
