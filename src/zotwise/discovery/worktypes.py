"""Work types discovery keeps: the one allow list, mapped per source.

Journal articles, reviews, letters, preprints and book chapters, in each source's spelling; whole books
are not kept. A stored candidate keeps the type its first sighting gave, without the source, so `kept_type`
checks against every source's spellings at once; no spelling one source uses for a kept type means a dropped
type in another. Case is ignored.

A candidate with no type at all is kept: nothing says it is not a paper, and recall comes first.
"""

import re
from typing import AbstractSet, Dict, FrozenSet, Optional, Sequence, Tuple

CROSSREF, OPENALEX, EUROPEPMC, SEMANTICSCHOLAR = "crossref", "openalex", "europepmc", "semanticscholar"

KEPT: Dict[str, FrozenSet[str]] = {
    CROSSREF: frozenset({"journal-article", "posted-content", "book-chapter"}),
    OPENALEX: frozenset({"article", "review", "letter", "preprint", "book-chapter"}),
    # Europe PMC's publication types come in two spellings: its own (research-article) and MEDLINE's
    # (Journal Article).
    EUROPEPMC: frozenset({"research-article", "journal article", "review-article", "review", "systematic review",
                          "letter", "preprint"}),
    # Semantic Scholar's `publicationTypes`, lower-cased as every check here is.
    SEMANTICSCHOLAR: frozenset({"journalarticle", "review", "lettersandcomments", "booksection"}),
}
ALL_KEPT: FrozenSet[str] = frozenset().union(*KEPT.values())

# What the feeds ask the source for when the `types` cut is on.
OPENALEX_TYPE_FILTER = "type:" + "|".join(sorted(KEPT[OPENALEX]))
CROSSREF_JOURNAL_TYPE_FILTER = "type:journal-article"

# Europe PMC types that mark a record as not a paper even when it also carries "Journal Article" (MEDLINE tags
# an editorial or an erratum with both).
EUROPEPMC_NOT_PAPER: FrozenSet[str] = frozenset({
    "editorial", "comment", "published erratum", "erratum", "correction", "retraction of publication",
    "retraction notice", "news", "interview", "biography", "abstract", "case reports", "case-report"})


def kept_type(work_type: Optional[str]) -> bool:
    """True for a kept type, or no type at all; False for any other type, known or not."""
    if work_type is None or not work_type.strip():
        return True
    return work_type.strip().lower() in ALL_KEPT


def europepmc_type(pub_types: Sequence[str]) -> Optional[str]:
    """The one type a Europe PMC record is stored under: a not-a-paper type when it has one, else its first
    kept type, else its first type."""
    lowered = [str(t).strip() for t in pub_types if str(t).strip()]
    for t in lowered:
        if t.lower() in EUROPEPMC_NOT_PAPER:
            return t
    for t in lowered:
        if t.lower() in KEPT[EUROPEPMC]:
            return t
    return lowered[0] if lowered else None


# Semantic Scholar types dropped under the types cut. Any other type is unknown here and kept.
S2_DROPPED: FrozenSet[str] = frozenset({"dataset", "editorial", "news", "conference", "book"})


def s2_type(pub_types: Optional[Sequence[str]]) -> Optional[str]:
    """The one type a Semantic Scholar record is stored under: a dropped type when it has one (as Europe PMC's
    not-a-paper types win), else its first kept type, else None. An unknown type is stored as None, not as its
    name: an unknown type is kept, and `kept_type` would drop a name it does not know."""
    names = [str(t).strip() for t in pub_types or () if str(t).strip()]
    for t in names:
        if t.lower() in S2_DROPPED:
            return t
    for t in names:
        if t.lower() in KEPT[SEMANTICSCHOLAR]:
            return t
    return None


# findpapers' `PaperType` values (BibTeX entry types) in the spellings kept above; any other value is
# stored as itself, which `kept_type` drops (proceedings, whole books, theses, reports, misc).
FINDPAPERS_KEPT: Dict[str, str] = {"article": "article", "inbook": "book-chapter", "incollection": "book-chapter"}
# bioRxiv and medRxiv DOIs: 10.1101 up to 2025-11-29, 10.64898 from 2025-11-30. Both stay, as old DOIs keep theirs
# (the DOIs the bioRxiv API answers for).
SHARED_RXIV_PREFIX = "10.1101/"
RXIV_DOI_PREFIXES = (SHARED_RXIV_PREFIX, "10.64898/")
# DOIs that are preprints whatever the source calls them: bioRxiv and medRxiv's new prefix, ChemRxiv, arXiv. The one
# list every record builder and the published-version finder read, so a server's new prefix is added here once and
# reaches all. 10.1101 is not in it: Cold Spring Harbor's journals (Genome Research, Genes & Development, ...) share
# it with bioRxiv, so such a DOI is a preprint when Crossref's type for it is posted-content, or, with no Crossref
# type known, when it has bioRxiv's own shape (`preprint_doi`).
PREPRINT_DOI_PREFIXES = ("10.64898/", "10.26434/", "10.48550/")
POSTED_CONTENT = "posted-content"
# bioRxiv and medRxiv's own 10.1101 DOIs: dated (10.1101/2025.11.20.600001) or, before December 2019, a bare number
# (10.1101/123456). The journals' DOIs start with letters (10.1101/gr., gad., cshperspect., ...).
RXIV_SHAPE = re.compile(r"^10\.1101/(?:\d{4}\.\d{2}\.\d{2}\.\d{6,}|\d+)$")


def rxiv_shaped(doi: Optional[str]) -> bool:
    """A 10.1101 DOI of bioRxiv's (and medRxiv's) own shape."""
    return bool(RXIV_SHAPE.match((doi or "").strip().lower()))


def preprint_doi(doi: Optional[str], crossref_type: Optional[str] = None) -> bool:
    """Whether the DOI says the paper is a preprint: a preprint server's own prefix, or bioRxiv's shared 10.1101
    when Crossref's type is posted-content. A source that gives no Crossref type passes None; then a 10.1101 DOI
    of bioRxiv's own shape is a preprint, and a journal's is not."""
    if not doi:
        return False
    if doi.startswith(PREPRINT_DOI_PREFIXES):
        return True
    if not doi.startswith(SHARED_RXIV_PREFIX):
        return False
    if crossref_type:
        return crossref_type.lower() == POSTED_CONTENT
    return rxiv_shaped(doi)


def findpapers_type(paper_type: Optional[str], found_in: AbstractSet[str],
                    doi: Optional[str]) -> Tuple[Optional[str], bool]:
    """(stored type, is preprint) of a findpapers paper. Preprints: `unpublished`, an arXiv-only paper with no
    DOI, and preprint-server DOIs. No type at all is stored as None (kept)."""
    value = str(paper_type).strip().lower() if paper_type else None
    arxiv_only = doi is None and set(found_in) == {"arxiv"}
    if value == "unpublished" or arxiv_only or preprint_doi(doi):
        return "preprint", True
    if value is None:
        return None, False
    return FINDPAPERS_KEPT.get(value, value), False
