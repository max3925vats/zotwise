"""Fake Crossref and OpenAlex clients: the same `get` as refs.client.HttpClient, no network."""

import urllib.parse
from typing import Any, Dict, List, Mapping, Optional, Tuple

from zotwise.net.hosts import HostState, Lane, HostProfile
from zotwise.net.http import HttpClient
from zotwise.refs.client import CROSSREF_API, OPENALEX_API, NetworkError

# A host with no rate to speak of, for tests of the client's error handling rather than its spacing.
FAST = HostProfile("test", {"all": Lane(1e9, 1)}, {k: "all" for k in ("get", "list", "search", "single")}, 1)


def http_client(headers: Mapping[str, str], params: Mapping[str, str], sleep, clock=None) -> HttpClient:
    """A real HttpClient on its own fast host; `sleep` records backoff waits."""
    host = HostState(FAST, clock=clock or (lambda: 0.0), sleep=lambda s: None)
    return HttpClient(host, headers, params, lambda url, p: "list", sleep=sleep)


class FakeOpenAlex:
    """`works`: DOI -> (short work id, referenced short ids). A DOI absent here is unknown to OpenAlex.
    `retracted`: DOIs answered with is_retracted true; every other work answers false, as OpenAlex does."""

    def __init__(self, works: Optional[Dict[str, Tuple[str, List[str]]]] = None) -> None:
        self.works = works or {}
        self.retracted: set = set()
        self.calls: List[Dict[str, str]] = []
        self.down = False

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        assert url == f"{OPENALEX_API}/works"
        self.calls.append(dict(params))
        if self.down:
            raise NetworkError("HTTP 503 from openalex")
        dois = params["filter"][len("doi:"):].split("|")
        return {"results": [{"id": f"https://openalex.org/{self.works[d][0]}", "doi": f"https://doi.org/{d.upper()}",
                             "referenced_works": [f"https://openalex.org/{w}" for w in self.works[d][1]],
                             "is_retracted": d in self.retracted}
                            for d in dois if d in self.works]}


def message(doi: str, family: str, year: int, title: str = "", volume: str = "", page: str = "",
            score: float = 70.0) -> Dict[str, Any]:
    msg: Dict[str, Any] = {"DOI": doi, "title": [title] if title else [], "score": score,
                           "author": [{"family": family, "given": "A.", "sequence": "first"}],
                           "issued": {"date-parts": [[year]]}}
    if volume:
        msg["volume"] = volume
    if page:
        msg["page"] = page
    return msg


class FakeCrossref:
    """`by_doi`: DOI -> message for /works/{doi}; `by_query`: verbatim string -> top search hit."""

    def __init__(self) -> None:
        self.by_doi: Dict[str, Dict[str, Any]] = {}
        self.by_query: Dict[str, Dict[str, Any]] = {}
        self.calls: List[str] = []
        self.down = False

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        if self.down:
            raise NetworkError("HTTP 503 from crossref")
        if url == f"{CROSSREF_API}/works":
            text = params["query.bibliographic"]
            self.calls.append(text)
            hit = self.by_query.get(text)
            return {"message": {"items": [hit] if hit else []}}
        # Decoded as Crossref does: the client quotes every reserved character, not only "/".
        doi = urllib.parse.unquote(url[len(f"{CROSSREF_API}/works/"):])
        self.calls.append(f"doi:{doi}")
        return {"message": self.by_doi[doi]} if doi in self.by_doi else None
