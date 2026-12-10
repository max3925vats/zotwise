"""What an alert's target URL says about its paper, read from the URL alone (no network).

- `ignored_kind`: links to things that are never a candidate (patents, conference talks and abstracts, theses,
  OpenReview), recognised by host and path in IGNORED. A Google Books link is not ignored: it often points at a
  real chapter, which the title search finds (the title rule's coverage check keeps a whole book from matching).
- `leads`: the identifiers the URL holds, in the order the resolver tries them. A printed DOI comes with its
  cleaned form and up to MAX_TRIMS shorter forms (trailing path segments dropped), since a publisher's link
  often runs on past the DOI (`10.1093/nar/gkab434/6290544`) and only a registry can tell where a DOI ends.
  The other identifiers convert to a DOI exactly (an RSC article ID, a Hindawi path) or name a record a
  registry looks up (an Elsevier PII, a PubMed or PMC ID, a Europe PMC preprint ID).
"""

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import unquote, urlparse

from ...refs.match import extract_doi

# Lead kinds: a DOI to check as it is (`doi`), or an identifier a registry turns into one.
DOI, PII, PMID, PMCID, PPR, RS, PREPRINTS = "doi", "pii", "pmid", "pmcid", "ppr", "rs", "preprints"
MAX_TRIMS = 3


@dataclass(frozen=True)
class Lead:
    """One identifier: `kind`, the DOIs to try in order (for `doi`, `rs` and `preprints`), the raw value (for
    the others), whether it was printed as a DOI (`printed`) and a short note on where it came from."""

    kind: str
    tries: Tuple[str, ...]
    value: str
    printed: bool
    note: str


# (host pattern, path or query pattern or None, kind). Hosts match the end of the URL's host, so a subdomain
# counts. Add a row to recognise another site; the kind is what the listing's match_note says.
IGNORED: Tuple[Tuple[str, Optional[str], str], ...] = (
    ("patents.google.com", None, "patent"),                         # Google Patents
    ("patentimages.storage.googleapis.com", None, "patent"),        # Google Patents' PDF store
    ("freepatentsonline.com", None, "patent"),                      # FreePatentsOnline
    ("patentscope.wipo.int", None, "patent"),                       # WIPO PATENTSCOPE
    ("worldwide.espacenet.com", None, "patent"),                    # Espacenet
    ("", r"/patents?/", "patent"),                                  # any site's patent pages
    ("aps.org", r"/meeting/", "conference abstract"),               # APS meeting talks (meetings., archive.)
    ("confex.com", None, "conference abstract"),                    # AIChE and other Confex meeting apps
    ("sciforum.net", None, "conference abstract"),                  # MDPI's Sciforum conference papers
    ("dc.engconfintl.org", None, "conference abstract"),            # ECI conference abstracts
    ("phantomsfoundation.com", None, "conference abstract"),        # Phantoms Foundation conference abstracts
    ("proquest.com", r"diss=y|/dissertations?", "thesis"),          # ProQuest Dissertations
    ("diva-portal.org", None, "thesis"),                            # DiVA (Nordic theses)
    ("ethos.bl.uk", None, "thesis"),                                # British Library EThOS
    ("ohiolink.edu", None, "thesis"),                               # OhioLINK ETD Center
    ("etd.iisc.ac.in", None, "thesis"),                             # IISc theses
    ("etda.libraries.psu.edu", None, "thesis"),                     # Penn State theses
    ("webthesis.biblio.polito.it", None, "thesis"),                 # Politecnico di Torino theses
    ("theses.fr", None, "thesis"),                                  # French theses
    ("tesisenred.net", None, "thesis"),                             # Spanish theses
    ("openreview.net", None, "openreview"),                         # OpenReview submissions
)


def _host_matches(host: str, pattern: str) -> bool:
    if not pattern:
        return True
    if pattern.endswith("."):                       # a domain with any country ending (books.google.)
        return host.startswith(pattern) or f".{pattern}" in host
    return host == pattern or host.endswith(f".{pattern}")


def ignored_kind(url: Optional[str]) -> Optional[str]:
    """The kind of thing a never-a-candidate link points at, or None."""
    if not url:
        return None
    parts = urlparse(url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    rest = f"{parts.path}?{parts.query}".lower()
    for host_pattern, path_pattern, kind in IGNORED:
        if _host_matches(host, host_pattern) and (path_pattern is None or re.search(path_pattern, rest)):
            return kind
    return None


# A printed DOI's end: anything a publisher appends after it (a format, a file, a page kind).
_TAIL = re.compile(r"(?:/(?:full|abstract|pdf|epdf|pdfdirect|meta|html|summary|fulltext|references|figures|short)"
                   r"|\.full\.pdf|\.full|\.short|\.abstract|\.pdf|_reference\.pdf)$", re.I)
_FILES = re.compile(r"/(?:attachment|suppl_file|suppl|asset)/.*$", re.I)


def clean_doi(raw: str) -> Tuple[str, ...]:
    """The DOIs to try for one printed in a URL: the cleaned whole, then up to MAX_TRIMS shorter forms, each
    one trailing path segment less (never past `prefix/suffix`)."""
    doi = re.split(r"[?#&]", unquote(raw))[0].strip().lower().rstrip(".,;:/")
    doi = _FILES.sub("", doi)
    while True:
        cut = _TAIL.sub("", doi).rstrip("/")
        if cut == doi:
            break
        doi = cut
    if not re.match(r"10\.\d{4,9}/\S", doi):
        return ()
    tries = [doi]
    while len(tries) <= MAX_TRIMS and doi.count("/") > 1:
        doi = doi.rsplit("/", 1)[0]
        tries.append(doi)
    return tuple(tries)


_RXIV = re.compile(r"(?:bio|med)rxiv\.org/.*?\b(\d{4}\.\d{2}\.\d{2}\.(?:\d{8}|\d{6}))(?!\d)", re.I)
# The bioRxiv IDs from before dated IDs (2019 and earlier): six digits, in the content path.
_RXIV_OLD = re.compile(r"biorxiv\.org/content/(?:biorxiv/early/\d{4}/\d{2}/\d{2}/|10\.1101/)?(\d{6})(?:v\d+)?(?:[/.?]|$)",
                       re.I)
_ARXIV = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
_ADS_ARXIV = re.compile(r"adsabs\.harvard\.edu/abs/\d{4}arXiv(\d{4})\.?(\d{4,5})[A-Z.]", re.I)
_NATURE = re.compile(r"nature\.com/articles/([A-Za-z0-9.-]+?)(?:_reference\.pdf|\.pdf|[/?#_]|$)", re.I)
# An Elsevier PII: S, the journal's ISSN, two year digits, five digits and a check character; Cell prints it
# with hyphens and the year in brackets (S0006-3495(22)02070-7).
_PII = re.compile(r"/pii/(S\d{4}-?\d{3}[\dX](?:\(\d{2}\)|\d{2})\d{5}-?[\dX])", re.I)
_CELL_PII = re.compile(r"/(S\d{4}-\d{3}[\dX]\(\d{2}\)\d{5}-[\dX])", re.I)
_RSC = re.compile(r"pubs\.rsc\.org/.*/(?:articlelanding|articlepdf|articlehtml)/\d{4}/\w+/"
                  r"([a-z]\d[a-z]{2}\d{5}[a-z]|[a-z]\d{6}[a-z])\b", re.I)
_PUBMED = re.compile(r"(?:pubmed\.ncbi\.nlm\.nih\.gov/|ncbi\.nlm\.nih\.gov/pubmed/|europepmc\.org/(?:article|abstract)"
                     r"/med/)(\d{1,9})\b", re.I)
_PMC = re.compile(r"(?:ncbi\.nlm\.nih\.gov/(?:pmc/)?articles/|europepmc\.org/(?:article|abstract)/pmc/)pmc(\d+)\b", re.I)
_PPR = re.compile(r"europepmc\.org/(?:article|abstract)/ppr/(ppr\d+)\b", re.I)
_HINDAWI = re.compile(r"hindawi\.com/journals/[a-z0-9]+/(\d{4})/(\d+)", re.I)
_PNAS = re.compile(r"pnas\.org/content/(?:[^?#]*/)?e?(\d{10})(?:[./?#]|$)", re.I)
_SCIADV = re.compile(r"advances\.sciencemag\.org/content/(?:advances/)?\d+/\d+/(e[a-z]{3}\d{4})", re.I)
_RSQ = re.compile(r"researchsquare\.com/article/rs-(\d+)(?:/v(\d+))?", re.I)
_PREPRINTS = re.compile(r"preprints\.org/manuscript/(\d{6}\.\d{4})(?:/v(\d+))?", re.I)


# bioRxiv and medRxiv's DOI prefix: 10.1101 for IDs dated up to 2025-11-29, 10.64898 from 2025-11-30 (read from
# the alert store's DOIs). A link naming a prefix is believed; a bare dated ID tries its date's prefix first, then
# the other, and the registry check settles which is registered.
RXIV_OLD_PREFIX, RXIV_NEW_PREFIX = "10.1101", "10.64898"
RXIV_NEW_FROM = "2025.11.30"


def rxiv_dois(ident: str, url: str = "") -> Tuple[str, ...]:
    """The DOIs to try for a dated bioRxiv or medRxiv ID, the likelier first."""
    if f"{RXIV_NEW_PREFIX}/" in url:
        first = RXIV_NEW_PREFIX
    elif f"{RXIV_OLD_PREFIX}/" in url:
        first = RXIV_OLD_PREFIX
    else:
        first = RXIV_NEW_PREFIX if ident[:10] >= RXIV_NEW_FROM else RXIV_OLD_PREFIX
    second = RXIV_OLD_PREFIX if first == RXIV_NEW_PREFIX else RXIV_NEW_PREFIX
    return (f"{first}/{ident}", f"{second}/{ident}")


def normalise_pii(raw: str) -> str:
    """`S0006-3495(22)02070-7` and `S0006349522020707` alike to the bare form Crossref lists."""
    return re.sub(r"[-()]", "", raw).upper()


def _known(url: str) -> List[Lead]:
    """The forms that give a DOI directly: preprint servers' IDs and Nature article IDs."""
    out: List[Lead] = []
    m = _RXIV.search(url)
    if m:
        out.append(Lead(DOI, rxiv_dois(m.group(1), url), "", False, "biorxiv id"))
    elif _RXIV_OLD.search(url):
        out.append(Lead(DOI, (f"10.1101/{_RXIV_OLD.search(url).group(1)}",), "", False, "biorxiv id"))  # type: ignore[union-attr]
    for pattern, note in ((_ARXIV, "arxiv id"), (_ADS_ARXIV, "ads arxiv id")):
        m = pattern.search(url)
        if m:
            ident = m.group(1) if note == "arxiv id" else f"{m.group(1)}.{m.group(2)}"
            out.append(Lead(DOI, (f"10.48550/arxiv.{ident}",), "", False, note))
    m = _NATURE.search(url)
    if m:
        file = "nature reference file" if "_reference.pdf" in url.lower() else "nature id"
        out.append(Lead(DOI, (f"10.1038/{m.group(1).lower()}",), "", False, file))
    return out


def _converted(url: str) -> List[Lead]:
    """Identifiers that are not printed DOIs: exact conversions first, then registry lookups."""
    out: List[Lead] = []
    m = _RSC.search(url)
    if m:
        out.append(Lead(DOI, (f"10.1039/{m.group(1).lower()}",), "", False, "rsc id"))
    m = _HINDAWI.search(url)
    if m:
        out.append(Lead(DOI, (f"10.1155/{m.group(1)}/{m.group(2)}",), "", False, "hindawi path"))
    m = _PNAS.search(url)
    if m:
        out.append(Lead(DOI, (f"10.1073/pnas.{m.group(1)}",), "", False, "pnas path"))
    m = _SCIADV.search(url)
    if m:
        out.append(Lead(DOI, (f"10.1126/sciadv.{m.group(1).lower()}",), "", False, "science advances path"))
    m = _RSQ.search(url)
    if m:
        base = f"10.21203/rs.3.rs-{m.group(1)}"
        out.append(Lead(RS, (f"{base}/v{m.group(2)}",) if m.group(2) else (), base, False, "research square id"))
    m = _PREPRINTS.search(url)
    if m:
        base = f"10.20944/preprints{m.group(1)}"
        out.append(Lead(PREPRINTS, (f"{base}.v{m.group(2)}",) if m.group(2) else (), base, False, "preprints.org id"))
    m = _PII.search(url) or _CELL_PII.search(url)
    if m:
        out.append(Lead(PII, (), normalise_pii(m.group(1)), False, "elsevier pii"))
    m = _PUBMED.search(url)
    if m:
        out.append(Lead(PMID, (), m.group(1), False, "pubmed id"))
    m = _PMC.search(url)
    if m:
        out.append(Lead(PMCID, (), f"PMC{m.group(1)}", False, "pmc id"))
    m = _PPR.search(url)
    if m:
        out.append(Lead(PPR, (), m.group(1).upper(), False, "europe pmc preprint id"))
    return out


def leads(url: Optional[str]) -> List[Lead]:
    """Every identifier in the URL, in the order the resolver tries them: preprint-server and Nature IDs,
    a printed DOI (cleaned, then trimmed), then the converted identifiers."""
    if not url:
        return []
    text = unquote(url)
    out = _known(text)
    raw = extract_doi(text)
    if raw:
        tries = clean_doi(raw)
        seen = {t for lead in out for t in lead.tries}
        if tries and not set(tries) & seen:
            out.append(Lead(DOI, tries, raw, True, "doi in url"))
    return out + _converted(text)


__all__ = ["DOI", "IGNORED", "Lead", "MAX_TRIMS", "PII", "PMCID", "PMID", "PPR", "PREPRINTS", "RS", "clean_doi",
           "ignored_kind", "leads", "normalise_pii"]
