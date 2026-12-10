"""The resolver: a listing's link to its paper's DOI, in order, stopping at the first that holds.

1. Ignored kinds (patents, conference talks and abstracts, theses, OpenReview): `ignored`, never a candidate
   (urlforms.IGNORED). A Google Books link goes on to the title search.
2. A DOI in the link (and the preprint-server and Nature IDs that are DOIs), cleaned, then trimmed one trailing
   path segment at a time until a registered DOI is found: `doi_in_url`.
3. Identifiers that convert exactly (Elsevier PII, RSC article ID, PubMed, PMC and Europe PMC IDs, Hindawi,
   PNAS and Science Advances paths, Research Square and Preprints.org IDs): `id_converted`.
4. The article page, on allowed hosts only (page.Pages): `page`.
5. The Crossref title search (the title rule), 10 results in one request; among those the rule accepts, a
   journal article first, then a book chapter, then a preprint, then any other kept type, the higher-ranked
   first within a type: `crossref`.
6. `unmatched`.
"Registered" means OpenAlex, Crossref or DataCite knows the DOI. Every record found is checked and followed
(checks.check); a dataset sends the resolver on to its next step, a retracted or withdrawn paper makes the
listing `ignored`, and so does a record that is not a paper (notpaper.py): a notice with no paper found, or paratext,
with `match_note` `not a paper: <reason>`. A preprint is then replaced by its published version when one exists (preprint.py).
"""

from dataclasses import dataclass, replace
from typing import List, Optional, Tuple

from ..notpaper import NOTICE, PARATEXT, not_a_paper
from ..store import Candidate
from . import urlforms as uf
from .checks import KEEP, REJECT, check
from .match import CROSSREF, DOI_IN_URL, ID_CONVERTED, IGNORED, PAGE, UNMATCHED, TitleRule, decision
from .page import Pages
from ..published import PreprintFinder, is_preprint
from .registry import Record, Registry, crossref_record

TITLE_ROWS = 10
# Among results the title rule accepts: the published article first.
TYPE_ORDER = {"journal-article": 0, "book-chapter": 1, "posted-content": 2}
KNOWN_FORMS = ("biorxiv id", "arxiv id", "ads arxiv id", "nature id", "nature reference file")
# A link into a whole book's PDF at a page (`book.pdf#page=181`) is about one chapter: the book's DOI is not the
# listing's paper, so the title search finds the chapter.
BOOK_TYPES = frozenset({"book", "monograph", "edited-book", "reference-book", "book-set", "book-series"})
# Records for a whole journal, series or proceedings volume: never the paper when a trimmed DOI lands on one.
NOT_A_PAPER = "not a paper"
NOTICE_UNFOLLOWED = "notice with no paper found"     # checks.check's note for a notice it could not follow
CONTAINER_TYPES = frozenset({"journal", "journal-issue", "journal-volume", "book-series", "book-set", "proceedings",
                             "proceedings-series", "report-series"})


@dataclass(frozen=True)
class Resolution:
    """What one listing resolved to. `cand` is the record kept (None for ignored and unmatched); `note` says
    how; `resolved_from` the DOI or ID read before any following or preprint swap; `rank` the title search rank
    of the result taken; `preprint_doi` the preprint a published version replaced; `confidence` how sure the match
is, set once the listing is rated."""

    match: str
    cand: Optional[Candidate] = None
    note: str = ""
    resolved_from: Optional[str] = None
    score: Optional[float] = None
    rank: Optional[int] = None
    preprint_doi: Optional[str] = None
    rec: Optional[Record] = None
    confidence: Optional[str] = None     # high, medium, low or suspect, for a matched listing (confidence.py)


def _join(*parts: str) -> str:
    return "; ".join(p for p in parts if p)


class Resolver:
    """One pass's resolver: its registry, title rule, page step and preprint finder."""

    def __init__(self, reg: Registry, rule: TitleRule, pages: Optional[Pages] = None,
                 preprints: Optional[PreprintFinder] = None) -> None:
        self.reg = reg
        self.rule = rule
        self.pages = pages
        self.preprints = preprints or PreprintFinder(reg, rule)

    def prefetch(self, urls: List[Optional[str]]) -> None:
        """OpenAlex in batches for every DOI the links could give, before they are tried one by one."""
        dois = [t for url in urls if not uf.ignored_kind(url) for lead in uf.leads(url) for t in lead.tries]
        self.reg.prefetch(dois)

    def _kept(self, rec: Record, match: str, note: str, raw: Optional[str]) -> Optional[Resolution]:
        """The record checked: a Resolution when kept or ignored; None when rejected (go on)."""
        c = check(self.reg, rec)
        if c.verdict == REJECT:
            if c.note == NOTICE_UNFOLLOWED:
                # A notice whose paper was not found: what it names is not a paper, and the title search would
                # only find the notice again.
                return Resolution(IGNORED, note=f"{NOT_A_PAPER}: {NOTICE}", resolved_from=rec.cand.doi)
            return None
        if c.verdict != KEEP or c.rec is None:
            return Resolution(IGNORED, note=c.note, resolved_from=rec.cand.doi)
        # Checked after following, so a correction typed as an article has gone to its paper first; what is left
        # here is a notice with nothing to follow, or paratext (a cover, a contents list, an editorial board).
        # A type alone (a whole book, a proceedings paper) is left to the staged cuts, as on every other feed.
        reason = not_a_paper(c.rec.cand.title, c.rec.work_type)
        if reason in (NOTICE, PARATEXT):
            return Resolution(IGNORED, note=f"{NOT_A_PAPER}: {reason}", resolved_from=c.rec.cand.doi)
        return Resolution(match, c.rec.cand, _join(note, c.note), c.followed_from or raw, 1.0, rec=c.rec)

    def _lead_dois(self, lead: uf.Lead) -> Tuple[str, ...]:
        if lead.kind == uf.DOI:
            return lead.tries
        if lead.kind in (uf.RS, uf.PREPRINTS):
            sep = "/v" if lead.kind == uf.RS else ".v"
            return lead.tries or (f"{lead.value}{sep}1",)
        found = {uf.PII: lambda: self.reg.by_pii(lead.value),
                 uf.PMID: lambda: self.reg.by_pubmed(pmid=lead.value),
                 uf.PMCID: lambda: self.reg.by_pubmed(pmcid=lead.value),
                 uf.PPR: lambda: self.reg.by_ppr(lead.value)}[lead.kind]()
        return (found,) if found else ()

    def by_link(self, url: Optional[str]) -> Optional[Resolution]:
        """Steps 1 to 4; None when the link gives no paper."""
        kind = uf.ignored_kind(url)
        if kind:
            return Resolution(IGNORED, note=kind)
        for lead in uf.leads(url):
            match = DOI_IN_URL if lead.printed or lead.note in KNOWN_FORMS else ID_CONVERTED
            for doi in self._lead_dois(lead):
                rec = self.reg.lookup(doi)
                if rec is None:
                    continue
                if rec.work_type in BOOK_TYPES and "#page=" in (url or ""):
                    break
                trimmed = "trimmed" if lead.kind == uf.DOI and doi != lead.tries[0] else ""
                if trimmed and rec.work_type in CONTAINER_TYPES:
                    break                     # a shorter form named the journal or series, not the paper
                raw = None if lead.kind in (uf.DOI, uf.RS, uf.PREPRINTS) else f"{lead.kind}:{lead.value}"
                got = self._kept(rec, match, _join(lead.note, trimmed), raw)
                if got is not None:
                    return got
                break                         # registered but rejected (a dataset): this lead is done
        if self.pages is not None:
            printed = self.pages.doi(url)
            tries = uf.clean_doi(printed) if printed else ()
            for d in tries[:1]:
                rec = self.reg.lookup(d)
                if rec is not None:
                    return self._kept(rec, PAGE, "article page", None)
        return None

    def by_title(self, title: str, surname: Optional[str], year: Optional[int]) -> Resolution:
        """Steps 5 and 6."""
        query = f"{title} {surname or ''}".strip()
        items = self.reg.title_search(query, TITLE_ROWS)
        accepted: List[Tuple[int, int, float, Record]] = []
        best_ratio = 0.0
        for rank, item in enumerate(items, start=1):
            rec = crossref_record(item)
            if rec is None or not rec.cand.doi:
                continue
            _, ok, ratio = decision(title, surname, year, rec.cand, self.rule)
            best_ratio = max(best_ratio, ratio)
            if ok:
                accepted.append((TYPE_ORDER.get(rec.work_type, 3), rank, ratio, rec))
        for _, rank, ratio, rec in sorted(accepted, key=lambda a: (a[0], a[1])):
            got = self._kept(rec, CROSSREF, f"title rank {rank}", None)
            if got is not None:
                return replace(got, score=round(ratio, 4), rank=rank)
        return Resolution(UNMATCHED, score=round(best_ratio, 4), note="no title match")

    def finish(self, res: Resolution) -> Resolution:
        """The last step: a kept preprint replaced by its published version, else its latest
        registered version."""
        if res.rec is None or res.cand is None or not is_preprint(res.rec):
            return res
        published, source = self.preprints.published(res.rec)
        if published is None:
            latest = self.preprints.latest_version(res.rec)
            if latest.cand.doi == res.rec.cand.doi:
                return res
            return replace(res, cand=latest.cand, rec=latest, note=_join(res.note, "latest preprint version"),
                           resolved_from=res.resolved_from or res.rec.cand.doi)
        # The candidate carries its preprint's DOI, so storing it merges the preprint's candidate into it.
        cand = replace(published.cand, preprint_doi=res.rec.cand.doi)
        return replace(res, cand=cand, rec=published, preprint_doi=res.rec.cand.doi,
                       resolved_from=res.rec.cand.doi, note=_join(res.note, f"published version from {source}"))


__all__ = ["KNOWN_FORMS", "NOT_A_PAPER", "Resolution", "Resolver", "TITLE_ROWS", "TYPE_ORDER"]
