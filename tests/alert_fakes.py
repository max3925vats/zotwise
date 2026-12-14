"""Recorded-response fakes for the alert resolver: OpenAlex, Crossref, DataCite, Europe PMC, arXiv, bioRxiv and
publisher pages, each a client object with the shared client's `get` (or `get_text`). No network."""

from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import unquote

from zotwise.net.http import Blocked, BudgetExhausted, NetworkError

from discovery_fakes import crossref_item, openalex_work

Calls = List[Tuple[str, Dict[str, str]]]


def oa_work(doi: str, title: str = "An OpenAlex work", author: str = "Ann Holloway", work_type: str = "article",
            retracted: bool = False, locations: Optional[List[Dict[str, Any]]] = None, year: int = 2026) -> Dict[str, Any]:
    work = openalex_work(f"W{abs(hash(doi)) % 10 ** 8}", doi, title=title, author=author)
    work.update({"type": work_type, "is_retracted": retracted, "locations": locations or [], "publication_year": year})
    return work


def cr_item(doi: str, title: str = "A work", family: str = "Holloway", work_type: str = "journal-article",
            year: int = 2026, **extra: Any) -> Dict[str, Any]:
    item = crossref_item(doi, title=title, family=family, **extra)
    item["type"] = work_type
    item["issued"] = {"date-parts": [[year, 1, 1]]}
    return item


class FakeOpenAlex:
    """`works`: DOI -> work. `pmids` and `pmcids`: ID -> DOI. `budget`: raise a budget stop on any call."""

    def __init__(self, works: Optional[Mapping[str, Dict[str, Any]]] = None, pmids: Optional[Mapping[str, str]] = None,
                 pmcids: Optional[Mapping[str, str]] = None, budget: bool = False) -> None:
        self.works = dict(works or {})
        self.pmids, self.pmcids = dict(pmids or {}), dict(pmcids or {})
        self.budget = budget
        self.calls: Calls = []

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        self.calls.append((url, dict(params)))
        if self.budget:
            raise BudgetExhausted("OpenAlex daily budget below 10%", reset="midnight")
        f = params.get("filter", "")
        if f.startswith("doi:"):
            return {"results": [self.works[d] for d in f[4:].split("|") if d in self.works], "meta": {}}
        if f.startswith("pmid:") or f.startswith("pmcid:"):
            table = self.pmids if f.startswith("pmid:") else self.pmcids
            doi = table.get(f.split(":", 1)[1])
            return {"results": [{"id": "W1", "doi": f"https://doi.org/{doi}"}] if doi else []}
        if "/works/doi:" in url:
            from urllib.parse import unquote
            return self.works.get(unquote(url.split("/works/doi:", 1)[1]))
        raise AssertionError(f"unexpected OpenAlex call {url} {params}")


class FakeCrossref:
    """`items`: DOI -> item (single lookups). `search`: (query, params) -> items. `pii`: PII -> DOIs."""

    def __init__(self, items: Optional[Mapping[str, Dict[str, Any]]] = None,
                 search: Optional[Callable[[str, Mapping[str, str]], List[Dict[str, Any]]]] = None,
                 pii: Optional[Mapping[str, List[str]]] = None, blocked: bool = False) -> None:
        self.items = dict(items or {})
        self.search = search or (lambda q, p: [])
        self.pii = dict(pii or {})
        self.blocked = blocked
        self.calls: Calls = []

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        self.calls.append((url, dict(params)))
        if self.blocked:
            raise Blocked("HTTP 403 from Crossref: crossref has blocked zotwise")
        if "/works/" in url:
            item = self.items.get(unquote(url.split("/works/", 1)[1]))      # the DOI is sent percent-encoded
            return {"message": item} if item else None
        f = params.get("filter", "")
        if f.startswith("alternative-id:"):
            return {"message": {"items": [{"DOI": d} for d in self.pii.get(f.split(":", 1)[1], [])]}}
        return {"message": {"items": self.search(params.get("query.bibliographic", ""), params)}}


class FakeJson:
    """A service answering by URL: `answers` maps a URL (or its start) to a body; anything else is a 404."""

    def __init__(self, answers: Optional[Mapping[str, Any]] = None, fail: bool = False) -> None:
        self.answers = dict(answers or {})
        self.fail = fail
        self.calls: Calls = []

    def _find(self, url: str, params: Mapping[str, str]) -> Any:
        self.calls.append((url, dict(params)))
        if self.fail:
            raise NetworkError(f"HTTP 503 from {url}")
        key = url if url in self.answers else params.get("query")
        return self.answers.get(key or "")

    @staticmethod
    def _status(answer: int, url: str) -> None:
        """An int answer is an HTTP status, raised as the real client does (net/http.py): a 404 is no answer
        (None), a 429 or 5xx is an outage after its retries, any other 4xx is not."""
        if answer == 404:
            return
        if answer == 429 or answer >= 500:
            raise NetworkError(f"HTTP {answer} from {url} after 5 tries", status=answer)
        raise NetworkError(f"HTTP {answer} from {url}", outage=False, status=answer)

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        answer = self._find(url, params)
        if isinstance(answer, int):
            self._status(answer, url)
            return None
        return answer

    def get_text(self, url: str, params: Mapping[str, str]) -> Optional[str]:
        answer = self._find(url, params)
        if isinstance(answer, int):
            self._status(answer, url)
            return None
        return answer


def datacite_body(doi: str, title: str, general: str = "Text", family: str = "Holloway", year: int = 2026) -> Dict[str, Any]:
    return {"data": {"attributes": {"doi": doi, "titles": [{"title": title}], "publicationYear": year,
                                    "creators": [{"familyName": family, "givenName": "B"}],
                                    "types": {"resourceTypeGeneral": general}, "publisher": "Zenodo"}}}


def arxiv_feed(entries: Mapping[str, Optional[str]]) -> str:
    """An arXiv API Atom feed: arXiv ID -> journal DOI (or None)."""
    parts = []
    for ident, doi in entries.items():
        doi_tag = f"<arxiv:doi>{doi}</arxiv:doi>" if doi else ""
        parts.append(f"<entry><id>http://arxiv.org/abs/{ident}v2</id>{doi_tag}</entry>")
    return ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:arxiv="http://arxiv.org/schemas/atom">' + "".join(parts) + "</feed>")


__all__ = ["FakeCrossref", "FakeJson", "FakeOpenAlex", "arxiv_feed", "cr_item", "datacite_body", "oa_work"]
