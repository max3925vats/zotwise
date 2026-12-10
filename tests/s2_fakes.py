"""A fake Semantic Scholar client for the s2_recs tests: no request leaves the process."""

from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from zotwise.net.http import NetworkError


class FakeS2:
    """Answers the paper batch from `known` (DOI -> paperId) and the recommendations call with `recs`.
    `fail` maps a URL fragment to an exception raised on a request to it. Every call is recorded."""

    def __init__(self, known: Optional[Mapping[str, str]] = None, recs: Optional[List[Dict[str, Any]]] = None,
                 fail: Optional[Mapping[str, Exception]] = None,
                 batch: Optional[Callable[[List[str]], Any]] = None) -> None:
        self.known = dict(known or {})
        self.recs = list(recs or [])
        self.fail = dict(fail or {})
        self.batch = batch
        self.calls: List[Tuple[str, Dict[str, str], Any]] = []

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        raise AssertionError("s2_recs only POSTs")

    def post(self, url: str, params: Mapping[str, str], body: Any) -> Optional[Any]:
        self.calls.append((url, dict(params), body))
        for fragment, exc in self.fail.items():
            if fragment in url:
                raise exc
        if url.endswith("/paper/batch"):
            ids = [i[len("DOI:"):] for i in body["ids"]]
            if self.batch is not None:
                return self.batch(ids)
            return [{"paperId": self.known[d]} if d in self.known else None for d in ids]
        if "/recommendations/" in url:
            return {"recommendedPapers": self.recs}
        raise NetworkError(f"unexpected {url}", outage=False)

    def batch_calls(self) -> List[List[str]]:
        return [b["ids"] for u, _, b in self.calls if u.endswith("/paper/batch")]

    def rec_calls(self) -> List[Tuple[str, Dict[str, str], Any]]:
        return [c for c in self.calls if "/recommendations/" in c[0]]


def s2_paper(pid: str, doi: Optional[str] = None, title: str = "A recommended work", **extra: Any) -> Dict[str, Any]:
    paper: Dict[str, Any] = {"paperId": pid, "externalIds": {"DOI": doi} if doi else {}, "title": title,
                             "abstract": None, "venue": "", "year": 2026, "publicationDate": "2026-11-01",
                             "authors": [{"authorId": "1", "name": "Ada B. Lovelace"}],
                             "publicationTypes": ["JournalArticle"], "journal": {"name": "J. Chrom. A"}}
    paper.update(extra)
    return paper
