"""Read-only client for Zotero 7's local API (http://localhost:23119/api/users/0/).

Only GET requests are ever made. The fetch function is injectable so tests run
against recorded responses and never touch a live Zotero.
"""

import http.client
import json
import logging
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

PAGE_SIZE = 100          # the API's maximum per request
TIMEOUT_S = 30
# The version question is asked before every app refresh; a Zotero that takes longer than this to answer it is
# treated as not answering, so the app never waits on it.
PROBE_TIMEOUT_S = 3

# A fetch takes a full URL and returns (response headers, parsed JSON body).
Fetch = Callable[[str], Tuple[Mapping[str, str], Any]]


class ZoteroUnreachable(Exception):
    """The local API did not answer, or answered with a refusal or something that is not JSON."""


class InventoryUnstable(ZoteroUnreachable):
    """The library changed during the read, or a count disagreed with Total-Results, on the read and
    on its one retry. A ZoteroUnreachable, so it takes the same path (no inventory written), but the commands exit
    1 for it, since Zotero answered; only a Zotero that does not answer is exit 2."""


def http_fetch(url: str, timeout: float = TIMEOUT_S) -> Tuple[Mapping[str, str], Any]:
    """GET one URL from the local API.

    Raises:
        ZoteroUnreachable: Connection refused, timeout, or an HTTP error status.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            headers, raw = dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        # 403 is what Zotero sends when the local API setting is off.
        raise ZoteroUnreachable(f"HTTP {exc.code} from {url}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        # OSError covers timeouts and resets, also mid-read; HTTPException a body cut short.
        raise ZoteroUnreachable(f"no answer from {url} ({exc})") from None
    try:
        return headers, json.loads(raw)
    except ValueError:
        raise ZoteroUnreachable(f"a reply that is not JSON from {url}") from None


def probe_fetch(url: str) -> Tuple[Mapping[str, str], Any]:
    """http_fetch with the short timeout of the version question."""
    return http_fetch(url, timeout=PROBE_TIMEOUT_S)


def current_version(fetch: Fetch, base: str) -> int:
    """The library's version now, from one request for a single item's version: the Last-Modified-Version header
    every list reply carries, the same value the full read records as `library_version`.

    Raises:
        ZoteroUnreachable: No answer, or a reply without the header.
    """
    url = f"{base.rstrip('/')}/items?format=versions&limit=1"
    headers, _ = fetch(url)
    version = _int(_header(headers, "Last-Modified-Version"), "Last-Modified-Version", url)
    if version is None:
        raise ZoteroUnreachable(f"no Last-Modified-Version from {url}")
    return version


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    """Case-insensitive header lookup (urllib and hand-written fixtures differ in case)."""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _int(value: Optional[str], name: str, url: str) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        raise ZoteroUnreachable(f"{name} {value!r} is not a number, from {url}") from None


def fetch_all(fetch: Fetch, base: str, path: str, page_size: int = PAGE_SIZE) -> Tuple[List[Dict[str, Any]], List[int]]:
    """Every record behind `path`, sorted by dateAdded so an edit during the read cannot reorder the pages.

    Total-Results drives the paging when the API sends it; a short page then does not end the read.
    Without it, an empty or short page does. Returns the records and the Last-Modified-Version seen on
    each page, so the caller can tell whether the library changed while it was being read.

    Raises:
        InventoryUnstable: The records read disagree with Total-Results.
    """
    records: List[Dict[str, Any]] = []
    versions: List[int] = []
    sep = "&" if "?" in path else "?"
    start = 0
    while True:
        url = f"{base.rstrip('/')}/{path}{sep}format=json&sort=dateAdded&direction=asc&limit={page_size}&start={start}"
        headers, page = fetch(url)
        if not isinstance(page, list):
            raise ZoteroUnreachable(f"a {type(page).__name__}, not a list of records, from {url}")
        version = _int(_header(headers, "Last-Modified-Version"), "Last-Modified-Version", url)
        if version is not None:
            versions.append(version)
        records.extend(page)
        total = _int(_header(headers, "Total-Results"), "Total-Results", url)
        start += len(page)
        if total is None:
            if not page or len(page) < page_size:
                return records, versions
            continue
        if start >= total or not page:
            if len(records) != total:
                raise InventoryUnstable(f"{path}: read {len(records)} records, Total-Results says {total}")
            return records, versions
