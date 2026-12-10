"""A fake web for the discovery feeds: urllib.request.urlopen answered from recorded-style responses.

The real clients (net.services) run against it, so paging, 429 handling, headers and secrets are tested
through the same code a real run uses. Every request is recorded with its full URL and headers.
"""

import io
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

KEY = "oa_SECRET_KEY_123"
MAILTO = "someone@example.com"

# (path, params) -> a JSON body, an int HTTP status, or (status, headers)
Route = Callable[[str, Dict[str, str]], Any]


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: Optional[Dict[str, str]] = None) -> None:
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeWeb:
    """Routes by host. `headers` adds response headers (OpenAlex's budget) to every 200 from a host."""

    def __init__(self, routes: Mapping[str, Route], headers: Optional[Mapping[str, Dict[str, str]]] = None) -> None:
        self.routes = dict(routes)
        self.headers = dict(headers or {})
        self.requests: List[Tuple[str, Dict[str, str]]] = []

    def params_of(self, host: str) -> List[Dict[str, str]]:
        return [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query)) for u, _ in self.requests
                if urllib.parse.urlsplit(u).hostname == host]

    def __call__(self, request: urllib.request.Request, timeout: float = 0) -> _Resp:
        url = request.full_url
        self.requests.append((url, dict(request.header_items())))
        parts = urllib.parse.urlsplit(url)
        answer = self.routes[parts.hostname](parts.path, dict(urllib.parse.parse_qsl(parts.query)))
        status, headers = 200, {}
        if isinstance(answer, int):
            status, answer = answer, None
        elif isinstance(answer, tuple):
            status, headers = answer
        if status != 200:
            raise urllib.error.HTTPError(url, status, "fake", headers, io.BytesIO(b""))
        return _Resp(json.dumps(answer).encode(), dict(self.headers.get(parts.hostname, {})))


def crossref_item(doi: str, title: str = "A work", family: str = "Smith", abstract: Optional[str] = None,
                  **extra: Any) -> Dict[str, Any]:
    item = {"DOI": doi, "title": [title], "author": [{"family": family, "given": "J."}],
            "container-title": ["J Chromatogr A"], "ISSN": ["0021-9673"], "issued": {"date-parts": [[2026, 11, 3]]},
            "type": "journal-article"}
    if abstract:
        item["abstract"] = abstract
    item.update(extra)
    return item


def crossref_page(items: List[Dict[str, Any]], next_cursor: Optional[str] = "NEXT") -> Dict[str, Any]:
    return {"status": "ok", "message": {"items": items, "next-cursor": next_cursor, "total-results": len(items)}}


def openalex_work(short_id: str, doi: Optional[str], title: str = "An OpenAlex work", author: str = "Ann Lee",
                  author_id: str = "A1", topics: Tuple[str, ...] = (), inverted: Optional[dict] = None) -> Dict[str, Any]:
    return {"id": f"https://openalex.org/{short_id}", "doi": f"https://doi.org/{doi}" if doi else None,
            "title": title, "abstract_inverted_index": inverted, "publication_year": 2026,
            "publication_date": "2026-11-10", "type": "article",
            "primary_location": {"source": {"display_name": "Biotechnol Bioeng", "issn": ["0006-3592"]}},
            "authorships": [{"author": {"id": f"https://openalex.org/{author_id}", "display_name": author}}],
            "topics": [{"id": f"https://openalex.org/{t}"} for t in topics]}


def openalex_page(works: List[Dict[str, Any]], next_cursor: Optional[str] = None) -> Dict[str, Any]:
    return {"meta": {"count": len(works), "next_cursor": next_cursor}, "results": works}


def europepmc_result(doi: Optional[str], title: str = "A Europe PMC paper.", abstract: Optional[str] = None,
                     source: str = "MED") -> Dict[str, Any]:
    return {"doi": doi, "title": title, "abstractText": abstract, "source": source, "pubYear": "2026",
            "firstPublicationDate": "2026-11-12",
            "journalInfo": {"journal": {"title": "J Chromatogr A", "issn": "0021-9673", "essn": "1873-3778"}},
            "authorList": {"author": [{"lastName": "Garcia", "firstName": "Maria"}]},
            "pubTypeList": {"pubType": ["research-article"]}}


def europepmc_page(results: List[Dict[str, Any]], cursor: str, next_cursor: str) -> Dict[str, Any]:
    return {"hitCount": len(results), "nextCursorMark": next_cursor, "request": {"cursorMark": cursor},
            "resultList": {"result": results}}
