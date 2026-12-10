"""The Europe PMC feed: each keyword query, limited to works first published in
the window. Rate 1 req/s, 1 in flight until Europe PMC's limits are verified."""

from typing import Sequence

from ..lists import Query
from ..records import from_europepmc
from .common import Clients, FeedResult, Window, europepmc_pages

NAME = "europepmc"
EUROPEPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


def query_string(query: Query, window: Window) -> str:
    return f"({query.europepmc}) AND FIRST_PDATE:[{window.start.isoformat()} TO {window.end.isoformat()}]"


def europepmc_feed(window: Window, clients: Clients, queries: Sequence[Query], result: FeedResult) -> None:
    for query in queries:
        params = {"query": query_string(query, window), "format": "json", "resultType": "core"}
        for found in europepmc_pages(clients.europepmc, result, EUROPEPMC_SEARCH, params):
            result.add(from_europepmc(found), query.name)
