"""The article page step: read the DOI a publisher prints in its page's meta tags.

Only for hosts on the allow list (`alert_page_hosts`), the ones that answer a plain scripted request; never for
the hosts in NEVER, which block scripts whatever the list says. One GET with zotwise's User-Agent, at most one
request a second to each host (its own host profile), no cookies, no retries past the shared client's. The DOI
comes from `citation_doi`, `dc.identifier` or `prism.doi`, else IEEE Xplore's page metadata (`"doi":"..."`). Any
failure ends this step only, and the title search takes over: a 404, a block (403), a page with no DOI, and a
timeout, server error or refused connection that outlasts the client's retries (left for the next pass, a link
that is dead or misspelt would be asked again on every pass for ever). A host that fails HOST_DOWN_AFTER times
in a row is not asked again in the pass. A PDF link is skipped: it has no meta tags.

Which hosts answered and which blocked is kept for the rematch report.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Sequence, Tuple
from urllib.parse import urlparse

from ...net.http import NetworkError, TextClient

# Answered a plain request with the DOI in the page when they were tried on 2026-12-01 (iopscience, intechopen,
# taylorfrancis by meta tag, ieeexplore by its page metadata); jstage and cambridge answered but the links tried
# were PDFs.
DEFAULT_PAGE_HOSTS: Tuple[str, ...] = ("iopscience.iop.org", "intechopen.com", "taylorfrancis.com",
                                       "ieeexplore.ieee.org", "jstage.jst.go.jp", "cambridge.org")
# These block scripted requests; never asked, even when listed. mdpi.com answered at first, then blocked
# scripted requests after about 400 of them in December 2026.
NEVER: Tuple[str, ...] = ("sciencedirect.com", "pubs.acs.org", "wiley.com", "researchgate.net", "mdpi.com")
_META = re.compile(r"<meta\b[^>]*>", re.I)
_NAME = re.compile(r"""\b(?:name|property)\s*=\s*["']\s*(citation_doi|dc\.identifier|prism\.doi)\s*["']""", re.I)
_CONTENT = re.compile(r"""\bcontent\s*=\s*["']([^"']+)["']""", re.I)
_JSON_DOI = re.compile(r'"doi"\s*:\s*"(10\.\d{4,9}/[^"\s]+)"', re.I)
_DOI = re.compile(r"10\.\d{4,9}/\S+")
HOST_DOWN_AFTER = 3        # outages in a row before a host is left alone for the rest of a pass


def doi_in_page(html: str) -> Optional[str]:
    """The first DOI in the page's DOI meta tags, else in its embedded metadata (IEEE Xplore)."""
    for tag in _META.findall(html):
        if _NAME.search(tag):
            content = _CONTENT.search(tag)
            m = _DOI.search(content.group(1)) if content else None
            if m:
                return m.group(0).rstrip(".,;").lower()
    m = _JSON_DOI.search(html)
    return m.group(1).lower() if m else None


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _on(host: str, names: Sequence[str]) -> bool:
    return any(host == n or host.endswith(f".{n}") for n in names)


@dataclass
class Pages:
    """The page step over one pass: the allow list, a client per host (`client_for`), what each host did."""

    allowed: Tuple[str, ...]
    client_for: Callable[[str], TextClient]
    answered: Counter = field(default_factory=Counter)
    blocked: Counter = field(default_factory=Counter)
    down: Counter = field(default_factory=Counter)      # outages in a row per host
    _clients: Dict[str, TextClient] = field(default_factory=dict)

    def allows(self, url: Optional[str]) -> bool:
        if not url:
            return False
        host = _host(url)
        path = urlparse(url).path.lower()
        return (_on(host, self.allowed) and not _on(host, NEVER)
                and not path.endswith(".pdf") and not path.endswith("/_pdf"))

    def doi(self, url: Optional[str]) -> Optional[str]:
        """The DOI the article page prints; None when the host is not allowed, blocks, or prints none."""
        if not url or not self.allows(url):
            return None
        host = _host(url)
        if self.down[host] >= HOST_DOWN_AFTER:
            return None                   # down for the rest of this pass: the title search takes over
        client = self._clients.get(host)
        if client is None:
            client = self._clients[host] = self.client_for(host)
        try:
            html = client.get_text(url, {})
        except NetworkError as exc:
            if exc.status in (401, 403):
                self.blocked[host] += 1
                return None
            if exc.outage:
                self.down[host] += 1
            return None
        self.down[host] = 0
        if html is None:
            return None
        self.answered[host] += 1
        return doi_in_page(html)


__all__ = ["DEFAULT_PAGE_HOSTS", "NEVER", "Pages", "doi_in_page"]
