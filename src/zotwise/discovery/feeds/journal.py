"""The journal feed: Crossref works created in the window, one request per journal.

All ISSNs of a journal go in one request as repeated `issn:` filters, which Crossref ORs. The created date
(DOI registration) is used, not the index date, which moves on every publisher re-deposit and would bring
old papers back as new. The sighting detail is the journal's first ISSN.
"""

from typing import Sequence

from ...net.services import CROSSREF_API
from ..lists import Journal
from ..records import from_crossref
from ..worktypes import CROSSREF_JOURNAL_TYPE_FILTER
from .common import Clients, FeedResult, Window, crossref_pages

NAME = "journal"
# Only what the candidates store keeps.
# `updated-by` carries a retraction or withdrawal mark, from the publisher or Retraction Watch.
CROSSREF_SELECT = "DOI,title,abstract,container-title,ISSN,issued,posted,author,type,updated-by"


def journal_feed(window: Window, clients: Clients, journals: Sequence[Journal], result: FeedResult,
                 types_cut: bool = False, bounded: bool = False) -> None:
    """`types_cut`: ask Crossref for journal articles only. `bounded` (the backfill):
    both ends of the window by publication date, since a registration date would bring every old DOI
    registered or re-registered in a past month."""
    types = f",{CROSSREF_JOURNAL_TYPE_FILTER}" if types_cut else ""
    dates = (f"from-pub-date:{window.start.isoformat()},until-pub-date:{window.end.isoformat()}" if bounded
             else f"from-created-date:{window.start.isoformat()}")
    for journal in journals:
        if not journal.issns:
            continue
        issns = ",".join(f"issn:{issn}" for issn in journal.issns)
        params = {"filter": f"{issns},{dates}{types}",
                  "select": CROSSREF_SELECT}
        for item in crossref_pages(clients.crossref, result, f"{CROSSREF_API}/works", params):
            result.add(from_crossref(item), journal.issns[0])
