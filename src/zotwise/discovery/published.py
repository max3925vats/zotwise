"""A preprint's published version, for the alert resolver and for every feed's preprint candidates (preprints.py).

For a record that is a preprint (a preprint DOI prefix, Crossref `posted-content`, OpenAlex or DataCite
`preprint`), the published version is looked for in order, stopping at the first found:
1. arXiv: its API's `arxiv:doi` field (IDs batched, up to ARXIV_BATCH a request, one request every 3 seconds).
2. bioRxiv and medRxiv: their API's published DOI.
3. Crossref's `is-preprint-of` relation (ChemRxiv, Research Square, Preprints.org, Authorea and others).
4. OpenAlex: a journal location's DOI, when OpenAlex has merged the preprint with its article.
5. A Crossref title search for journal articles only, accepted by the title rule, the first author agreeing and
   the year the preprint's or later.
The DOI found must be registered and pass the record checks (a retracted article is not taken). None found: the
preprint stays, as its latest registered version (ChemRxiv `.vN`, Research Square `/vN`, Preprints.org `.vN`).
"""

import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from ..net.http import NetworkError, TextClient, JsonClient
from ..net.services import ARXIV_API_URL, BIORXIV_API_URL
from ..refs.match import extract_doi
from .alerts.checks import KEEP, check
from .alerts.match import agreements, decision, TitleRule
from .alerts.registry import Record, Registry, crossref_record
from .store import Candidate, normalize_doi
from .worktypes import PREPRINT_DOI_PREFIXES, RXIV_DOI_PREFIXES, preprint_doi

logger = logging.getLogger(__name__)

ARXIV_BATCH = 50
ARXIV_PAUSE_S = 15 * 60     # after arXiv stops answering, the arXiv step rests this long
RXIV_PREFIXES = RXIV_DOI_PREFIXES     # the DOIs the bioRxiv API answers for
MAX_VERSION_PROBES = 6
# The sources in the order the resolver asks them. ALERT_ORDER is the alert resolver's; CANDIDATE_ORDER, for the
# feeds' preprints, asks OpenAlex's locations second: they come with the record already fetched in batches, so the
# one-request-per-preprint steps (bioRxiv, the Crossref relation, the title search) see fewer preprints. arXiv and
# bioRxiv each answer only for their own DOIs, so moving the locations ahead of bioRxiv changes the cost, not what
# a preprint can be matched to.
ARXIV, BIORXIV, RELATION, LOCATION, TITLE = ("arxiv", "biorxiv", "crossref relation", "openalex location",
                                             "title search")
ALERT_ORDER = (ARXIV, BIORXIV, RELATION, LOCATION, TITLE)
CANDIDATE_ORDER = (ARXIV, LOCATION, BIORXIV, RELATION, TITLE)
# Preprint servers beyond the shared list: Research Square, Preprints.org, Authorea, OSF Preprints, SSRN.
PREPRINT_PREFIXES = PREPRINT_DOI_PREFIXES + ("10.21203/rs.", "10.20944/preprints", "10.22541/au.", "10.31219/osf.",
                                             "10.2139/ssrn.")
_ARXIV_DOI = re.compile(r"^10\.48550/arxiv\.(.+)$", re.I)
_ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
# A versioned preprint DOI: ChemRxiv (`.v2` old, `-v2` new), Research Square (`/v2`), Preprints.org (`.v2`).
_VERSION = re.compile(r"^(?P<base>.+?)(?P<sep>\.v|/v|-v)(?P<n>\d+)$", re.I)


def is_preprint(rec: Record) -> bool:
    doi = rec.cand.doi or ""
    return (bool(rec.cand.is_preprint) or rec.work_type in ("posted-content", "preprint")
            or doi.startswith(PREPRINT_PREFIXES))


def arxiv_id(doi: Optional[str]) -> Optional[str]:
    m = _ARXIV_DOI.match(doi or "")
    return m.group(1) if m else None


def parse_arxiv(feed: str) -> Dict[str, str]:
    """arXiv ID (no version) -> the journal DOI its Atom entry gives, for the entries that give one."""
    out: Dict[str, str] = {}
    try:
        root = ET.fromstring(feed)
    except ET.ParseError:
        return out
    for entry in root.findall("a:entry", _ATOM):
        ident = (entry.findtext("a:id", "", _ATOM) or "").rsplit("/abs/", 1)[-1]
        ident = re.sub(r"v\d+$", "", ident.strip())
        doi = normalize_doi(entry.findtext("arxiv:doi", "", _ATOM) or "")
        if ident and doi:
            out[ident.lower()] = doi
    return out


@dataclass
class PreprintFinder:
    """The lookup over one pass. `found` counts the source of each published version found."""

    reg: Registry
    rule: TitleRule
    arxiv: Optional[TextClient] = None
    biorxiv: Optional[JsonClient] = None
    found: Dict[str, int] = field(default_factory=dict)
    arxiv_refused: str = ""            # set when arXiv refuses its API: the step is off for the pass
    clock: Callable[[], float] = time.monotonic
    arxiv_paused_until: float = 0.0    # after arXiv stops answering (429s, timeouts): no arXiv request until then
    _arxiv: Dict[str, Optional[str]] = field(default_factory=dict)

    def prefetch_arxiv(self, dois: List[Optional[str]]) -> None:
        """arXiv's published DOIs for these preprints, ARXIV_BATCH IDs a request."""
        ids = sorted({i.lower() for i in (arxiv_id(d) for d in dois) if i and i.lower() not in self._arxiv})
        if self.arxiv is None or self.arxiv_refused or not ids or self.clock() < self.arxiv_paused_until:
            return
        for start in range(0, len(ids), ARXIV_BATCH):
            group = ids[start:start + ARXIV_BATCH]
            self.reg.counts["arxiv"] += 1
            try:
                feed = self.arxiv.get_text(ARXIV_API_URL, {"id_list": ",".join(group), "max_results": str(len(group))})
            except NetworkError as exc:
                if not exc.outage:
                    # arXiv refuses (a 403 is a block on this network, whatever the User-Agent): its step is off for
                    # the pass, said once, and the other sources look for the published version.
                    self.arxiv_refused = f"arXiv refused its API ({exc}); the arXiv step is off for this pass"
                    logger.warning(self.arxiv_refused)
                    return
                # Down or throttling us (its retries spent): these IDs stay unknown, so their listings are left for the
                # next pass (never cached as preprints with no published version), and arXiv gets a rest. arXiv
                # never stops the pass: the other services carry on.
                self.arxiv_paused_until = self.clock() + ARXIV_PAUSE_S
                logger.warning("arXiv did not answer (%s); no arXiv request for %.0f min, its listings are left for "
                               "the next pass", exc, ARXIV_PAUSE_S / 60)
                return
            self.reg.answered()
            got = parse_arxiv(feed or "")
            for i in group:
                self._arxiv[i] = got.get(i)

    def _from_arxiv(self, doi: str) -> Optional[str]:
        ident = arxiv_id(doi)
        if not ident:
            return None
        if ident.lower() not in self._arxiv:
            self.prefetch_arxiv([doi])
        if ident.lower() not in self._arxiv and self.arxiv is not None and not self.arxiv_refused:
            raise NetworkError(f"arXiv did not answer for {ident}")
        return self._arxiv.get(ident.lower())

    def _from_biorxiv(self, doi: str) -> Optional[str]:
        if self.biorxiv is None or not doi.startswith(RXIV_PREFIXES):
            return None
        # medRxiv's dated IDs end in 8 digits, bioRxiv's in 6 (and the old ones are 6 digits alone).
        server = "medrxiv" if re.search(r"\.\d{8}$", doi) else "biorxiv"
        self.reg.counts["biorxiv"] += 1
        try:
            # `details`, not `pubs`: `pubs` cannot read a 10.64898 DOI (tried 2026-12-02), `details` reads both
            # prefixes and gives each version's `published` DOI ("NA" while there is none).
            body = self.biorxiv.get(f"{BIORXIV_API_URL}/details/{server}/{doi}", {})
        except NetworkError as exc:
            self.reg.failed("biorxiv", exc)
            raise
        self.reg.answered()
        for item in reversed((body or {}).get("collection") or []):     # the latest version first
            value = str(item.get("published") or "")
            published = normalize_doi(value) if value.upper() != "NA" else None
            if published:
                return published
        return None

    def _from_relation(self, rec: Record) -> Optional[str]:
        rec = self.reg.with_crossref(rec)
        for r in rec.relation.get("is-preprint-of") or []:
            if isinstance(r, dict) and str(r.get("id-type") or "").lower() == "doi":
                return normalize_doi(str(r.get("id") or ""))
        return None

    @staticmethod
    def _from_locations(rec: Record) -> Optional[str]:
        own = rec.cand.doi
        for loc in rec.locations:
            source = loc.get("source") or {}
            if str(source.get("type") or "") != "journal":
                continue
            doi = normalize_doi(extract_doi(str(loc.get("landing_page_url") or "")) or "")
            # A 10.1101 DOI of bioRxiv's own shape is a preprint even where OpenAlex types its source a journal;
            # a Cold Spring Harbor journal's 10.1101 DOI is the published version.
            if doi and doi != own and not doi.startswith(PREPRINT_PREFIXES) and not preprint_doi(doi):
                return doi
        return None

    def _from_title(self, cand: Candidate) -> Optional[str]:
        surname = (cand.authors[0].get("family") if cand.authors else None) or None
        if not surname:
            return None
        items = self.reg.title_search(f"{cand.title} {surname}", 10, {"filter": "type:journal-article"})
        for item in items:
            found = crossref_record(item)
            if found is None or not found.cand.doi:
                continue
            _, accepted, _ = decision(cand.title, surname, None, found.cand, self.rule)
            surname_ok, _ = agreements(surname, None, found.cand)
            later = cand.year is None or found.cand.year is None or found.cand.year >= cand.year
            if accepted and surname_ok and later:
                return found.cand.doi
        return None

    def published(self, rec: Record, order: Sequence[str] = ALERT_ORDER) -> Tuple[Optional[Record], str]:
        """(the published version's checked record, which source gave it), or (None, "") to keep the preprint.
        The sources are asked in `order`."""
        doi = rec.cand.doi or ""
        sources: Dict[str, Callable[[], Optional[str]]] = {
            ARXIV: lambda: self._from_arxiv(doi), BIORXIV: lambda: self._from_biorxiv(doi),
            RELATION: lambda: self._from_relation(rec), LOCATION: lambda: self._from_locations(rec),
            TITLE: lambda: self._from_title(rec.cand)}
        for name in order:
            step = sources[name]
            try:
                target = step()
            except NetworkError as exc:
                # A service that is down leaves the listing for the next pass; a refusal (4xx) is a no.
                if exc.outage:
                    raise
                target = None
            if not target or target == doi:
                continue
            found = self.reg.lookup(target)
            if found is None:
                continue
            checked = check(self.reg, found)
            if checked.verdict == KEEP and checked.rec is not None:
                self.found[name] = self.found.get(name, 0) + 1
                return checked.rec, name
        return None, ""

    def latest_version(self, rec: Record) -> Record:
        """The latest registered version of a versioned preprint DOI; the record as it is otherwise."""
        m = _VERSION.match(rec.cand.doi or "")
        if not m or not (rec.cand.doi or "").startswith(PREPRINT_PREFIXES):
            return rec
        best = rec
        # These servers register with Crossref, so a probe is one Crossref lookup; the first missing version ends it.
        for n in range(int(m.group("n")) + 1, int(m.group("n")) + 1 + MAX_VERSION_PROBES):
            try:
                item = self.reg.crossref_item(f"{m.group('base')}{m.group('sep')}{n}")
            except NetworkError:
                break
            nxt = crossref_record(item) if item else None
            if nxt is None:
                break
            # A later version that is withdrawn (or otherwise not kept) ends the probe at the last good one.
            checked = check(self.reg, nxt)
            if checked.verdict != KEEP or checked.rec is None:
                break
            best = checked.rec
        return best


__all__ = ["ALERT_ORDER", "ARXIV_BATCH", "CANDIDATE_ORDER", "PREPRINT_PREFIXES", "PreprintFinder", "arxiv_id",
           "is_preprint", "parse_arxiv"]
