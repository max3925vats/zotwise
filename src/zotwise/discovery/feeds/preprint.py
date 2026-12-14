"""The preprint feed: Crossref posted content from ChemRxiv and bioRxiv in the window."""

from ...net.services import CROSSREF_API
from ..records import from_crossref
from .common import Clients, FeedResult, Window, crossref_pages
from .journal import CROSSREF_SELECT

NAME = "preprint"
# bioRxiv and medRxiv register DOIs from 2025-11-30 under 10.64898; older ones stay under 10.1101, so ask both.
PREFIXES = (("10.26434", "ChemRxiv"), ("10.1101", "bioRxiv"), ("10.64898", "bioRxiv and medRxiv"))


def preprint_feed(window: Window, clients: Clients, result: FeedResult, bounded: bool = False) -> None:
    """`bounded` (the backfill): the posted date's end as well as its start."""
    dates = f"from-posted-date:{window.start.isoformat()}"
    if bounded:
        dates += f",until-posted-date:{window.end.isoformat()}"
    for prefix, _server in PREFIXES:
        params = {"filter": f"prefix:{prefix},type:posted-content,{dates}",
                  "select": CROSSREF_SELECT}
        for item in crossref_pages(clients.crossref, result, f"{CROSSREF_API}/works", params):
            result.add(from_crossref(item, is_preprint=True), prefix)
