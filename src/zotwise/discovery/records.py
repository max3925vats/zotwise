"""Turning one service's work record into a candidate.

Titles: every builder passes its title through `title_text`, so JATS, HTML
and MathML come out as plain text, sub- and superscripts inline (`H<sub>2</sub>O` is `H2O`).
Abstracts: Crossref's JATS markup is stripped to plain text, OpenAlex's inverted index is rebuilt in word
order, Europe PMC's `abstractText` loses its HTML tags. Each candidate records where its abstract came from;
a record without one is a title-only candidate (the store sets `title_only`).
"""

import html
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .store import Candidate, normalize_doi
from .vectors import rebuild_abstract
from .worktypes import europepmc_type, preprint_doi, s2_type

CROSSREF, OPENALEX, EUROPEPMC, SEMANTICSCHOLAR = "crossref", "openalex", "europepmc", "semanticscholar"
# The OpenAlex fields a work candidate needs (the author and topic feeds, alert matching); referenced works give
# library_cites.
OPENALEX_SELECT = ("id,doi,title,abstract_inverted_index,primary_location,publication_year,publication_date,"
                   "authorships,type,referenced_works,primary_topic,language,is_retracted,ids")
# A candidate's `retracted` flag: NULL unknown, then these. It only goes up (store.upsert).
NOT_RETRACTED, RETRACTED, WITHDRAWN = 0, 1, 2
# Crossref update types that mean the paper is gone: Crossref's own and those of the Retraction Watch data it
# includes.
RETRACTED_BY = frozenset({"retraction", "removal"})
WITHDRAWN_BY = frozenset({"withdrawal"})
# Europe PMC marks a retracted paper with this publication type.
EUROPEPMC_RETRACTED = "retracted publication"

_TAG = re.compile(r"<[^>]+>")
_BLOCK_END = re.compile(r"</(?:jats:)?(?:p|title|sec|list-item|h\d)\s*>", re.IGNORECASE)
_ABSTRACT_TITLE = re.compile(r"<(jats:)?title[^>]*>\s*abstract\s*</(jats:)?title\s*>", re.IGNORECASE)
_SPACE = re.compile(r"\s+")
# Titles: only something shaped like a tag is a tag, so "p < 0.05 ... > 1" in a plain title is kept.
_TITLE_TAG = re.compile(r"</?[A-Za-z][\w:.-]*(?:\s[^<>]*)?/?>")
# A MathML annotation repeats the formula (TeX, say): dropped whole, so the formula is not there twice.
_ANNOTATION = re.compile(r"<((?:mml:)?annotation(?:-xml)?)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_MATH = re.compile(r"<((?:mml:)?math)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_BETWEEN_TAGS = re.compile(r">\s+<")
TITLE_ROUNDS = 3          # decode-and-drop rounds at most
_PREPRINT_TYPES = frozenset({"posted-content", "preprint"})
_PMID_URL = re.compile(r"(\d+)/?$")
_PMCID = re.compile(r"(PMC\d+)", re.IGNORECASE)
_ARXIV_ID = re.compile(r"(\d{4}\.\d{4,5})(?:v\d+)?$")


def markup_to_text(markup: Optional[str]) -> Optional[str]:
    """JATS or HTML abstract markup to plain text: tags dropped (a block's end becomes a space, so
    paragraphs do not run together), a heading that only says "Abstract" dropped, entities decoded."""
    if not markup or not markup.strip():
        return None
    text = _ABSTRACT_TITLE.sub(" ", markup)
    text = _BLOCK_END.sub(" ", text)
    text = html.unescape(_TAG.sub("", text))
    text = _SPACE.sub(" ", text).strip()
    return text or None


def title_text(raw: Any) -> Optional[str]:
    """A title as plain text: markup tags dropped (sub- and superscript text kept inline), MathML as its text,
    entities decoded, then tags dropped again until neither is left (so escaped tags go too), whitespace
    collapsed. A title with no markup or entity is only whitespace-collapsed, so a
    clean title is unchanged byte for byte. None for an empty one."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    if "<" not in raw and "&" not in raw:
        return _SPACE.sub(" ", raw).strip()
    text = raw
    # Escaped markup (`&lt;em&gt;`) only becomes a tag once decoded, so decoding and dropping repeat until the
    # text stops changing; three rounds cover markup escaped twice.
    for _ in range(TITLE_ROUNDS):
        before = text
        text = _ANNOTATION.sub("", text)
        # Inside a formula the line breaks between elements are layout, not spaces: <mi>H</mi> <mn>2</mn> is H2.
        text = _MATH.sub(lambda m: _BETWEEN_TAGS.sub("><", m.group(0)), text)
        text = html.unescape(_TITLE_TAG.sub("", text))
        if text == before:
            break
    return _SPACE.sub(" ", text).strip() or None


def _first(value: Any) -> Optional[str]:
    """Crossref puts titles and venues in lists; the first non-empty entry."""
    if isinstance(value, list):
        value = next((v for v in value if isinstance(v, str) and v.strip()), None)
    return _SPACE.sub(" ", value).strip() if isinstance(value, str) and value.strip() else None


def _date_parts(field: Any) -> Tuple[Optional[int], Optional[str]]:
    """Crossref `{"date-parts": [[2026, 11, 3]]}` to (year, ISO date as far as it goes)."""
    try:
        parts = [int(p) for p in (field or {}).get("date-parts", [[]])[0] if p is not None]
    except (TypeError, ValueError, IndexError):
        return None, None
    if not parts:
        return None, None
    return parts[0], "-".join([f"{parts[0]:04d}", *(f"{p:02d}" for p in parts[1:3])])


def update_kind(value: Any) -> str:
    """An update type as one form: `Retraction`, `expression_of_concern` and `expression of concern` alike."""
    return str(value or "").strip().lower().replace("_", "-").replace(" ", "-")


def updated_by(item: Mapping[str, Any]) -> Tuple[bool, bool]:
    """(retracted, withdrawn) from Crossref's `updated-by`, whatever each entry's `source` (the publisher, or
    `retraction-watch`) and whether or not it carries the notice's DOI: a Retraction Watch entry often has none,
    and the mark is what matters, not where the notice is."""
    kinds = {update_kind(u.get("type")) for u in item.get("updated-by") or [] if isinstance(u, dict)}
    return bool(kinds & RETRACTED_BY), bool(kinds & WITHDRAWN_BY)


def crossref_retracted(item: Mapping[str, Any]) -> Optional[int]:
    """The flag from a Crossref item. Crossref leaves `updated-by` out when there are no updates, so an item
    without one is unknown (None), not "not retracted"."""
    if not item.get("updated-by"):
        return None
    retracted, withdrawn = updated_by(item)
    return WITHDRAWN if withdrawn else RETRACTED if retracted else NOT_RETRACTED


def openalex_retracted(work: Mapping[str, Any]) -> Optional[int]:
    """The flag from an OpenAlex work's `is_retracted`; None when the request did not select it."""
    value = work.get("is_retracted")
    return None if not isinstance(value, bool) else RETRACTED if value else NOT_RETRACTED


def _text_id(value: Any) -> Optional[str]:
    """A plain identifier value (a number or a non-empty string) as text; None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    return value.strip() or None if isinstance(value, str) else None


def pmid_of(value: Any) -> Optional[str]:
    """A PubMed ID from a bare number or a pubmed URL (OpenAlex gives URLs)."""
    text = _text_id(value)
    m = _PMID_URL.search(text) if text else None
    return m.group(1) if m else None


def pmcid_of(value: Any) -> Optional[str]:
    """A PMC ID (PMC123) from a bare ID, a bare number or a PMC URL."""
    text = _text_id(value)
    if not text:
        return None
    m = _PMCID.search(text)
    if m:
        return m.group(1).upper()
    # OpenAlex's PMC URL ends in the bare number (.../pmc/articles/2731826).
    m = _PMID_URL.search(text) if text.isdigit() or "/pmc/" in text.lower() else None
    return f"PMC{m.group(1)}" if m else None


def arxiv_of(value: Any) -> Optional[str]:
    """A new-style arXiv ID (2401.01234, version dropped) from a bare ID or an arxiv.org URL."""
    text = _text_id(value)
    m = _ARXIV_ID.search(text.rstrip("/").removesuffix(".pdf")) if text else None
    return m.group(1) if m else None


def is_preprint_type(work_type: Any) -> bool:
    """Whether a Crossref or OpenAlex work type is a preprint's."""
    return str(work_type or "").lower() in _PREPRINT_TYPES


def from_crossref(item: Mapping[str, Any], is_preprint: Optional[bool] = None) -> Optional[Candidate]:
    """A Crossref `/works` item; None for an item with no title (nothing to judge it by)."""
    title = title_text(_first(item.get("title")))
    if not title:
        return None
    abstract = markup_to_text(item.get("abstract"))
    year, pub_date = _date_parts(item.get("posted") if is_preprint else None)
    if year is None:
        year, pub_date = _date_parts(item.get("issued"))
    authors = tuple({"family": a.get("family") or a.get("name"), "given": a.get("given")}
                    for a in item.get("author") or [] if isinstance(a, dict) and (a.get("family") or a.get("name")))
    work_type = item.get("type")
    return Candidate(title=title, doi=normalize_doi(item.get("DOI")), abstract=abstract,
                     abstract_source=CROSSREF if abstract else None, venue=_first(item.get("container-title")),
                     issns=tuple(item.get("ISSN") or ()), year=year, pub_date=pub_date, authors=authors,
                     work_type=work_type,
                     is_preprint=is_preprint if is_preprint is not None else work_type in _PREPRINT_TYPES,
                     retracted=crossref_retracted(item), isbn=_first(item.get("ISBN")))


def _split_name(display: str) -> Dict[str, Optional[str]]:
    """OpenAlex gives a display name only: the last word is taken as the family name."""
    words = display.split()
    return {"family": words[-1], "given": " ".join(words[:-1]) or None}


def short_openalex_id(value: Optional[str]) -> Optional[str]:
    """`https://openalex.org/W123` to `W123`."""
    return value.rsplit("/", 1)[-1] if value else None


def language_code(value: Any) -> Optional[str]:
    """OpenAlex `language` (ISO 639-1) in lower case; None when absent or not a string, so a missing or odd
    value reads as unknown and the language cut keeps the paper."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().lower()


def from_openalex(work: Mapping[str, Any]) -> Optional[Candidate]:
    """An OpenAlex work; None for one with no title."""
    title = title_text(work.get("title") or work.get("display_name"))
    if not title:
        return None
    try:
        abstract = rebuild_abstract(work.get("abstract_inverted_index"))
    except (AttributeError, TypeError):
        abstract = None
    source = ((work.get("primary_location") or {}).get("source") or {})
    authors = tuple(_split_name(a["author"]["display_name"]) for a in work.get("authorships") or []
                    if isinstance((a or {}).get("author"), dict) and (a["author"].get("display_name") or "").strip())
    work_type = work.get("type")
    year = work.get("publication_year")
    # Present only when the request selected it; an empty list is a known "cites nothing".
    refs = work.get("referenced_works")
    raw_ids = work.get("ids")
    ids: Mapping[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
    referenced = tuple(r for r in (short_openalex_id(w) for w in refs) if r) if isinstance(refs, list) else None
    return Candidate(title=title, doi=normalize_doi(work.get("doi")),
                     openalex_id=short_openalex_id(work.get("id")), abstract=abstract,
                     abstract_source=OPENALEX if abstract else None, venue=source.get("display_name"),
                     issns=tuple(source.get("issn") or ()), year=year if isinstance(year, int) else None,
                     pub_date=work.get("publication_date"), authors=authors, work_type=work_type,
                     is_preprint=work_type in _PREPRINT_TYPES, referenced_works=referenced,
                     primary_topic=short_openalex_id((work.get("primary_topic") or {}).get("id")),
                     language=language_code(work.get("language")), retracted=openalex_retracted(work),
                     pmid=pmid_of(ids.get("pmid")), pmcid=pmcid_of(ids.get("pmcid")))


def from_europepmc(result: Mapping[str, Any]) -> Optional[Candidate]:
    """A Europe PMC `resultType=core` result; None for one with no title."""
    title = title_text(result.get("title"))
    if not title:
        return None
    title = title[:-1] if title.endswith(".") else title   # Europe PMC ends titles with a full stop
    abstract = markup_to_text(result.get("abstractText"))
    journal = ((result.get("journalInfo") or {}).get("journal") or {})
    issns = tuple(v for v in (journal.get("issn"), journal.get("essn")) if v)
    authors: List[Dict[str, Optional[str]]] = []
    for a in ((result.get("authorList") or {}).get("author") or []):
        family = a.get("lastName") or a.get("collectiveName")
        if family:
            authors.append({"family": family, "given": a.get("firstName")})
    year = result.get("pubYear")
    pub_types: Sequence[str] = ((result.get("pubTypeList") or {}).get("pubType") or [])
    is_preprint = result.get("source") == "PPR" or any("preprint" in str(t).lower() for t in pub_types)
    return Candidate(title=title, doi=normalize_doi(result.get("doi")), abstract=abstract,
                     abstract_source=EUROPEPMC if abstract else None,
                     venue=journal.get("title") or (result.get("bookOrReportDetails") or {}).get("publisher"),
                     issns=issns, year=int(str(year)) if str(year or "").isdigit() else None,
                     pub_date=result.get("firstPublicationDate"), authors=tuple(authors),
                     work_type="preprint" if is_preprint else europepmc_type(pub_types),
                     is_preprint=is_preprint,
                     retracted=RETRACTED if any(str(t).strip().lower() == EUROPEPMC_RETRACTED for t in pub_types)
                     else NOT_RETRACTED, pmid=pmid_of(result.get("pmid")), pmcid=pmcid_of(result.get("pmcid")))


def from_semanticscholar(paper: Mapping[str, Any]) -> Optional[Candidate]:
    """A Semantic Scholar paper (graph or recommendations fields); None for one with no title. Semantic Scholar
    gives author display names only, split as OpenAlex's are."""
    title = title_text(paper.get("title"))
    if not title:
        return None
    ext = paper.get("externalIds") or {}
    doi = normalize_doi(ext.get("DOI")) if isinstance(ext.get("DOI"), str) else None
    abstract = paper.get("abstract") if isinstance(paper.get("abstract"), str) else None
    abstract = _SPACE.sub(" ", abstract).strip() if abstract else None
    venue = paper.get("venue") if isinstance(paper.get("venue"), str) and paper["venue"].strip() else None
    if venue is None:
        venue = ((paper.get("journal") or {}).get("name") or None) if isinstance(paper.get("journal"), dict) else None
    authors = tuple(_split_name(a["name"]) for a in paper.get("authors") or []
                    if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip())
    year = paper.get("year")
    journal = paper.get("journal")
    journal_name = journal.get("name") if isinstance(journal, dict) else None
    # With no DOI, an arXiv ID makes a preprint only when nothing says a journal version exists
    # (a PubMed or PMC ID, or a journal name).
    # Semantic Scholar gives no Crossref type, so a shared-prefix DOI is a preprint only in bioRxiv's own shape.
    is_preprint = (preprint_doi(doi) if doi
                   else bool(ext.get("ArXiv")) and not ext.get("PubMed") and not ext.get("PubMedCentral")
                   and not (isinstance(journal_name, str) and journal_name.strip()))
    return Candidate(title=title, doi=doi, abstract=abstract or None,
                     abstract_source=SEMANTICSCHOLAR if abstract else None, venue=venue,
                     year=year if isinstance(year, int) else None, pub_date=paper.get("publicationDate") or None,
                     authors=authors, work_type=s2_type(paper.get("publicationTypes")), is_preprint=is_preprint,
                     arxiv_id=arxiv_of(ext.get("ArXiv")), pmid=pmid_of(ext.get("PubMed")),
                     pmcid=pmcid_of(ext.get("PubMedCentral")))
