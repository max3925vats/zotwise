"""Is a DOI registered, and what is its record: OpenAlex, else Crossref, else DataCite.

Every answer is kept for the life of a Registry (one resolver pass), so a DOI is asked once. OpenAlex is asked
in batches (`prefetch`), Crossref and DataCite one DOI at a time. A record carries what the checks after it need
(the record's kind, retraction and withdrawal marks, Crossref's relations and update notices); Crossref's own
record is fetched when the checks need its relations (`with_crossref`).

Identifier lookups: an Elsevier PII through Crossref's `alternative-id` filter (exactly one result, else none);
a PubMed or PMC ID through OpenAlex, else Europe PMC's search by `EXT_ID`; a Europe PMC preprint ID through
Europe PMC.

A stop (the OpenAlex budget, a Crossref block, repeated outages) raises Stop; any other failed request raises
NetworkError for the caller to leave the listing for next time.
"""

import logging
import re
import time
import urllib.parse
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ...net.http import Blocked, BudgetExhausted, JsonClient, NetworkError
from ...net.services import CROSSREF_API, DATACITE_API, EUROPE_PMC_SEARCH, OPENALEX_API
from ..library_oa import BatchStats, fetch_batches
from ..records import OPENALEX_SELECT, from_crossref, from_openalex, is_preprint_type, update_kind, updated_by
from ..store import Candidate, normalize_doi

logger = logging.getLogger(__name__)

# What the checks need beyond a candidate: OpenAlex's retraction mark and its locations (for a published
# version), Crossref's relations and update notices.
SELECT_OA = OPENALEX_SELECT + ",locations"
CROSSREF_SELECT = ("DOI,title,author,issued,published-print,published-online,posted,volume,page,article-number,score,"
                   "type,update-to,updated-by,relation,container-title,ISSN,abstract")
STOP_AFTER_FAILURES = 3
STOP_AFTER_REFUSALS = 5
# What a DOI looks like once normalised: a value of another shape (a whole citation a publisher put in a DOI
# field) is never asked for, and counts as not registered.
_DOI_SHAPE = re.compile(r"10\.\d{4,9}/\S+")


def is_doi(value: Optional[str]) -> bool:
    return bool(value) and _DOI_SHAPE.fullmatch(value or "") is not None


def _path(doi: str) -> str:
    """The DOI as a URL path: anything outside ASCII or with a meaning in a URL percent-encoded, slashes kept."""
    return urllib.parse.quote(doi, safe="/")


class Stop(Exception):
    """The pass cannot go on now (OpenAlex budget, Crossref block, repeated outages); the rest waits."""


@dataclass(frozen=True)
class Record:
    """A registered DOI's record as the checks see it."""

    cand: Candidate
    source: str                                     # openalex, crossref or datacite
    work_type: str = ""                             # the source's own type, lower case
    retracted: bool = False
    withdrawn: bool = False
    # Crossref's `relation` (is-review-of, is-preprint-of ...) and `update-to` notices, when fetched.
    relation: Mapping[str, Any] = field(default_factory=dict)
    update_to: Tuple[Tuple[str, str], ...] = ()     # (DOI, update type) the record is a notice about
    crossref_seen: bool = False                     # Crossref's own record was read
    locations: Tuple[Mapping[str, Any], ...] = ()   # OpenAlex locations (a merged published version)


def _updates(item: Mapping[str, Any], key: str) -> Tuple[Tuple[str, str], ...]:
    """(DOI, type) of each update with a DOI: the papers a notice points at (`update-to`)."""
    out = []
    for u in item.get(key) or []:
        if isinstance(u, dict) and u.get("DOI"):
            out.append((normalize_doi(str(u["DOI"])) or "", update_kind(u.get("type"))))
    return tuple(out)


def crossref_record(item: Mapping[str, Any]) -> Optional[Record]:
    # The type tells a preprint, whose date is when it was posted (Crossref's `issued` can be a later year).
    cand = from_crossref(item, is_preprint=is_preprint_type(item.get("type")))
    if cand is None:
        return None
    retracted, withdrawn = updated_by(item)
    return Record(cand, "crossref", str(item.get("type") or "").lower(), retracted=retracted, withdrawn=withdrawn,
                  relation=item.get("relation") or {}, update_to=_updates(item, "update-to"), crossref_seen=True)


def openalex_record(work: Mapping[str, Any]) -> Optional[Record]:
    cand = from_openalex(work)
    if cand is None:
        return None
    return Record(cand, "openalex", str(work.get("type") or "").lower(), retracted=bool(work.get("is_retracted")),
                  locations=tuple(x for x in work.get("locations") or [] if isinstance(x, dict)))


def datacite_record(doi: str, data: Mapping[str, Any]) -> Optional[Record]:
    """A DataCite `/dois/<doi>` answer as a record; its general resource type is the type."""
    attrs = (data.get("data") or {}).get("attributes") or {}
    titles = [t.get("title") for t in attrs.get("titles") or [] if isinstance(t, dict) and t.get("title")]
    if not titles:
        return None
    authors = tuple({"family": c.get("familyName") or c.get("name"), "given": c.get("givenName")}
                    for c in attrs.get("creators") or [] if isinstance(c, dict) and (c.get("familyName") or c.get("name")))
    general = str((attrs.get("types") or {}).get("resourceTypeGeneral") or "").lower()
    year = attrs.get("publicationYear")
    cand = Candidate(title=str(titles[0]), doi=normalize_doi(attrs.get("doi") or doi), authors=authors,
                     year=int(str(year)) if str(year or "").isdigit() else None, venue=attrs.get("publisher"),
                     work_type=general, is_preprint=general == "preprint")
    return Record(cand, "datacite", general)


# Crossref types that mean "not the paper, follow it" (a review of one, a part of one).
CROSSREF_FOLLOW_TYPES = frozenset({"peer-review", "component"})


@dataclass
class Registry:
    """The lookups of one resolver pass, each answer kept. `counts` tallies requests per service."""

    openalex: JsonClient
    crossref: JsonClient
    datacite: Optional[JsonClient] = None
    europepmc: Optional[JsonClient] = None
    counts: Counter = field(default_factory=Counter)
    seconds: Dict[str, float] = field(default_factory=lambda: defaultdict(float))   # time waiting per service
    _oa: Dict[str, Optional[Dict[str, Any]]] = field(default_factory=dict)
    _cr: Dict[str, Optional[Dict[str, Any]]] = field(default_factory=dict)
    _dc: Dict[str, Optional[Dict[str, Any]]] = field(default_factory=dict)
    _outages: int = 0
    _refusals: int = 0

    def _call(self, service: str, client: JsonClient, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        """One request, counted; outages in a row stop the pass, a Crossref block or a budget stop at once."""
        self.counts[service] += 1
        start = time.monotonic()
        try:
            body = client.get(url, params)
        except (Blocked, BudgetExhausted) as exc:
            raise Stop(str(exc)) from None
        except NetworkError as exc:
            self.failed(service, exc)
            raise
        finally:
            self.seconds[service] += time.monotonic() - start
        self._outages = 0
        self._refusals = 0
        return body

    def failed(self, service: str, exc: NetworkError) -> None:
        """One failed request: outages in a row stop the pass (Stop), whichever service they came from; so do
        refusals (a 4xx) in a row, which mean a request zotwise builds wrongly, not one odd listing, and would
        otherwise leave a run of listings wrongly unmatched for good."""
        self._outages = self._outages + 1 if exc.outage else 0
        self._refusals = 0 if exc.outage else self._refusals + 1
        if self._outages >= STOP_AFTER_FAILURES:
            raise Stop(f"{service} unreachable after {self._outages} failed requests: {exc}") from None
        if self._refusals >= STOP_AFTER_REFUSALS:
            raise Stop(f"{service} refused {self._refusals} requests in a row: {exc}") from None

    def answered(self) -> None:
        self._outages = 0
        self._refusals = 0

    def prefetch(self, dois: List[str]) -> None:
        """OpenAlex in batches for the DOIs not asked yet; a DOI OpenAlex does not know is kept as None."""
        due = sorted({d for d in dois if d and d not in self._oa})
        if not due:
            return

        def on_batch(group: List[str], found: Dict[str, Dict[str, Any]]) -> None:
            for d in group:
                self._oa[d] = found.get(d)

        stats = fetch_batches(self.openalex, due, SELECT_OA, "alert DOIs", BatchStats(), on_batch)
        self.counts["openalex"] += stats.requests
        if stats.stopped:
            raise Stop(stats.stopped)

    def _openalex_work(self, doi: str) -> Optional[Dict[str, Any]]:
        if doi not in self._oa:
            self.prefetch([doi])
        return self._oa.get(doi)

    def crossref_item(self, doi: str, service: str = "crossref") -> Optional[Dict[str, Any]]:
        """Crossref's record for the DOI, asked once a pass; `service` is the name its request is counted under."""
        if not is_doi(doi):
            return None
        if doi not in self._cr:
            body = self._call(service, self.crossref, f"{CROSSREF_API}/works/{_path(doi)}", {})
            item = (body or {}).get("message")
            self._cr[doi] = item if isinstance(item, dict) else None
        return self._cr[doi]

    def _datacite(self, doi: str) -> Optional[Dict[str, Any]]:
        if self.datacite is None or not is_doi(doi):
            return None
        if doi not in self._dc:
            self._dc[doi] = self._call("datacite", self.datacite, f"{DATACITE_API}/dois/{_path(doi)}", {})
        return self._dc[doi]

    def lookup(self, doi: Optional[str]) -> Optional[Record]:
        """The DOI's record when any registry knows it; None when none does (not registered)."""
        doi = normalize_doi(doi)
        if not doi or not is_doi(doi):
            return None
        work = self._openalex_work(doi)
        if work is not None:
            rec = openalex_record(work)
            if rec is not None:
                return rec
        item = self.crossref_item(doi)
        if item is not None:
            rec = crossref_record(item)
            if rec is not None:
                return rec
        data = self._datacite(doi)
        return datacite_record(doi, data) if data else None

    def with_crossref(self, rec: Record, service: str = "crossref") -> Record:
        """The record with Crossref's relations, update notices and retraction marks added, when Crossref has
        it (a DataCite DOI has no Crossref record)."""
        if rec.crossref_seen or rec.source == "datacite" or not rec.cand.doi:
            return rec
        item = self.crossref_item(rec.cand.doi, service)
        if item is None:
            return replace(rec, crossref_seen=True)
        cr = crossref_record(item)
        if cr is None:
            return replace(rec, crossref_seen=True)
        # OpenAlex often types a peer review or a figure as an article; Crossref's type is what sends the checks
        # on to the paper itself, so it wins for those two. Any other OpenAlex type stays.
        keep_cr = rec.source == "openalex" and cr.work_type in CROSSREF_FOLLOW_TYPES
        return replace(rec, relation=cr.relation, update_to=cr.update_to, retracted=rec.retracted or cr.retracted,
                       withdrawn=rec.withdrawn or cr.withdrawn, crossref_seen=True,
                       work_type=cr.work_type if keep_cr else rec.work_type)

    def by_pii(self, pii: str) -> Optional[str]:
        """The DOI Crossref lists under this PII, when exactly one record has it."""
        body = self._call("crossref", self.crossref, f"{CROSSREF_API}/works",
                          {"filter": f"alternative-id:{pii}", "rows": "2", "select": "DOI"})
        items = ((body or {}).get("message") or {}).get("items") or []
        return normalize_doi(items[0].get("DOI")) if len(items) == 1 else None

    def by_pubmed(self, pmid: Optional[str] = None, pmcid: Optional[str] = None) -> Optional[str]:
        """The DOI of a PubMed or PMC record: OpenAlex first, Europe PMC when OpenAlex has none."""
        key = f"pmid:{pmid}" if pmid else f"pmcid:{pmcid}"
        body = self._call("openalex", self.openalex, f"{OPENALEX_API}/works",
                          {"filter": key, "select": "id,doi", "per-page": "2"})
        results = (body or {}).get("results") or []
        if len(results) == 1 and results[0].get("doi"):
            return normalize_doi(results[0]["doi"])
        query = f"EXT_ID:{pmid} AND SRC:MED" if pmid else f"PMCID:{pmcid}"
        return self._europepmc(query)

    def by_ppr(self, ppr: str) -> Optional[str]:
        """The DOI Europe PMC gives a preprint it lists (PPR IDs are Europe PMC's own)."""
        return self._europepmc(f"EXT_ID:{ppr} AND SRC:PPR")

    def _europepmc(self, query: str) -> Optional[str]:
        if self.europepmc is None:
            return None
        body = self._call("europepmc", self.europepmc, EUROPE_PMC_SEARCH,
                          {"query": query, "format": "json", "resultType": "lite", "pageSize": "2"})
        results = ((body or {}).get("resultList") or {}).get("result") or []
        return normalize_doi(results[0].get("doi")) if len(results) == 1 else None

    def title_search(self, query: str, rows: int, extra: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
        """Crossref's bibliographic search, `rows` results in one request."""
        params = {"query.bibliographic": query, "rows": str(rows), "select": CROSSREF_SELECT, **(extra or {})}
        body = self._call("crossref", self.crossref, f"{CROSSREF_API}/works", params)
        items = ((body or {}).get("message") or {}).get("items") or []
        for item in items:
            doi = normalize_doi(item.get("DOI"))
            if doi:
                self._cr.setdefault(doi, item)          # a search result is the full record: no second ask
        return [i for i in items if isinstance(i, dict)]


__all__ = ["CROSSREF_SELECT", "Record", "Registry", "SELECT_OA", "Stop", "crossref_record", "datacite_record",
           "is_doi", "openalex_record"]
