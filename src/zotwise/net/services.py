"""Clients for each service zotwise calls, built on the shared layer.

- OpenAlex: `openalex_api_key` as `Authorization: Bearer`, never in a URL; no mailto. With a key the
  faster profile; without one the slow one (the run report says to add a key).
- Crossref: the polite pool by `crossref_mailto`, as a `mailto` query parameter and in the User-Agent;
  without a contact, the public pool's slower profile.
- Europe PMC: no key and no contact address (`crossref_mailto` goes to Crossref only, never to another service).
- Semantic Scholar: `s2_api_key` as the `x-api-key` header when set, never in a URL; no email.
- arXiv's API: `arxiv_mailto` as the contact in the User-Agent, when set; never `crossref_mailto`. arXiv asks
  clients to identify themselves and refuses a bare User-Agent (HTTP 403), so it has a contact key of its own;
  empty sends the bare User-Agent.
- DataCite, bioRxiv's API and publisher article pages: no key and no contact address, the User-Agent only.
"""

import urllib.parse
from typing import Mapping, Optional

from .hosts import (ARXIV_API, BIORXIV_API, CROSSREF_POLITE, CROSSREF_PUBLIC, DATACITE, EUROPE_PMC, OPENALEX_NO_KEY,
                    OPENALEX_WITH_KEY, SEMANTIC_SCHOLAR, host, page_profile)
from .http import HttpClient

CROSSREF_API = "https://api.crossref.org"
OPENALEX_API = "https://api.openalex.org"
DATACITE_API = "https://api.datacite.org"
ARXIV_API_URL = "https://export.arxiv.org/api/query"
BIORXIV_API_URL = "https://api.biorxiv.org"
EUROPE_PMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
USER_AGENT = "zotwise/1.0"


def _segments(url: str) -> list:
    return [s for s in urllib.parse.urlparse(url).path.split("/") if s]


def openalex_kind(url: str, params: Mapping[str, str]) -> str:
    """`/works/<id>` is a get by ID (free, never refused); a `search` param or a `.search` filter is a
    search; any other entity listing (`/works?filter=...`) is a list."""
    if len(_segments(url)) >= 2:
        return "get"
    if params.get("search") or ".search" in (params.get("filter") or ""):
        return "search"
    return "list"


def crossref_kind(url: str, params: Mapping[str, str]) -> str:
    """`/works/<doi>` is a single record; `/works` and `/journals/<issn>/works` are lists and queries."""
    parts = _segments(url)
    return "single" if len(parts) >= 2 and parts[0] == "works" else "list"


# Crossref's 429s come with no Retry-After, and a retry a second later is refused again: retries after a 429 wait
# 5, 10, 20 and 40 s.
CROSSREF_BACKOFF_S = 5.0


def crossref_client(mailto: Optional[str]) -> HttpClient:
    """Crossref's polite pool: the contact as `mailto` on the query and in the User-Agent, nothing else. The first
    answer of each kind logs the pool and limits Crossref states (no URL, no contact)."""
    agent = contact_agent(mailto)
    return HttpClient(host(CROSSREF_POLITE if mailto else CROSSREF_PUBLIC), {"User-Agent": agent},
                      {"mailto": mailto} if mailto else {},
                      crossref_kind, blocks_on_403=True, backoff_start=CROSSREF_BACKOFF_S, log_rate_headers=True)


def openalex_client(api_key: Optional[str]) -> HttpClient:
    """OpenAlex: the key as a bearer token when set, and no email address."""
    headers = {"User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return HttpClient(host(OPENALEX_WITH_KEY if api_key else OPENALEX_NO_KEY), headers, {}, openalex_kind,
                      budget=True)


def europepmc_client() -> HttpClient:
    """Europe PMC's REST search: every call is a list (search) under one lane."""
    return HttpClient(host(EUROPE_PMC), {"User-Agent": USER_AGENT}, {}, lambda url, params: "list")


def s2_client(api_key: Optional[str]) -> HttpClient:
    """Semantic Scholar: the key as the `x-api-key` header when set (never in a URL), no email address.
    One lane at 1 req/s with or without a key."""
    headers = {"User-Agent": USER_AGENT}
    if api_key:
        headers["x-api-key"] = api_key
    return HttpClient(host(SEMANTIC_SCHOLAR), headers, {}, lambda url, params: "get")


def datacite_client() -> HttpClient:
    """DataCite's REST API: single DOI lookups, no key."""
    return HttpClient(host(DATACITE), {"User-Agent": USER_AGENT}, {}, lambda url, params: "get")


def contact_agent(contact: Optional[str]) -> str:
    """zotwise's User-Agent, with a contact address when one is set."""
    return f"{USER_AGENT} (mailto:{contact})" if contact else USER_AGENT


# arXiv asks for a longer backoff than the shared layer's default after a 429 or 503: waits of 5, 10, 20 and 40 s.
ARXIV_BACKOFF_S = 5.0


def arxiv_client(contact: Optional[str] = None) -> HttpClient:
    """arXiv's API (Atom, read with get_text) at one request every three seconds, the contact (`arxiv_mailto`)
    in the User-Agent."""
    return HttpClient(host(ARXIV_API), {"User-Agent": contact_agent(contact)}, {}, lambda url, params: "get",
                      backoff_start=ARXIV_BACKOFF_S)


def biorxiv_client() -> HttpClient:
    """bioRxiv and medRxiv's API: published-version lookups."""
    return HttpClient(host(BIORXIV_API), {"User-Agent": USER_AGENT}, {}, lambda url, params: "get")


def page_client(hostname: str) -> HttpClient:
    """One publisher host's article pages (read with get_text), one request a second, the User-Agent only."""
    return HttpClient(host(page_profile(hostname)), {"User-Agent": USER_AGENT}, {}, lambda url, params: "get")
