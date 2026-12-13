"""The one HTTP client: GET and POST JSON under a host's rate and in-flight caps.

Errors:
- 404 is an answer (None): the service has no such record.
- 429 waits `Retry-After` (a wait over RETRY_AFTER_CAP_S fails the request instead), or the client's backoff when
  there is none, halves the refused lane's rate and is counted per lane; each quiet stretch with no 429 (the
  host's `recover_after_s`, limits.RECOVER_AFTER_S by default) doubles it back toward its start.
- 5xx, transport errors and unreadable bodies retry with doubling backoff.
- Crossref 403 means zotwise is blocked: Blocked is raised and no further Crossref call is made.
- OpenAlex below 10 percent of the day's budget: list and search calls raise BudgetExhausted without a
  request; a get by ID still goes.
A failure is never cached by any caller. Secrets (the OpenAlex and Semantic Scholar keys) travel only
in headers; URLs are logged without their query. A client built with `log_rate_headers` logs a few named rate
headers of the first answer of each endpoint kind (RATE_HEADERS, values only); no other header is ever logged.
"""

import http.client
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, cast

from .hosts import BUDGET_FLOOR, HostState

logger = logging.getLogger(__name__)

TIMEOUT_S = 30
RETRIES = 4                 # after the first try: waits of 1, 2, 4, 8 seconds (from `backoff_start`; 5, 10,
                            # 20, 40 for Crossref and arXiv) unless Retry-After says otherwise
RETRY_AFTER_CAP_S = 300     # a longer Retry-After fails the request instead of waiting
# The rate headers Crossref sends with each answer: which pool served the request and the limits it states.
# None of them can carry the query or the contact address.
RATE_HEADERS = ("x-api-pool", "x-rate-limit-limit", "x-rate-limit-interval", "x-rate-limit-type",
                "x-concurrency-limit")


def _header(headers: Any, name: str) -> str:
    """One header's value, matched without regard to case (a dict in tests, an HTTPMessage live); `-` if absent."""
    if not headers:
        return "-"
    for key in headers.keys():
        if key.lower() == name:
            return str(headers[key])
    return "-"


class NetworkError(Exception):
    """No usable answer: never a reason to cache a string as unmatched. `outage` is True for transport
    errors, HTTP 429 and 5xx, the only failures that count toward stopping a stage for an outage;
    `status` is the HTTP status when there was one."""

    def __init__(self, message: str, outage: bool = True, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.outage = outage
        self.status = status


class Blocked(NetworkError):
    """Crossref answered 403: every further Crossref call in this run is refused without a request."""

    def __init__(self, message: str) -> None:
        super().__init__(message, outage=False, status=403)


class BudgetExhausted(NetworkError):
    """OpenAlex's daily budget is below the floor; list and search calls wait for `reset`."""

    def __init__(self, message: str, reset: Optional[str]) -> None:
        super().__init__(message, outage=False)
        self.reset = reset


class JsonClient(Protocol):
    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        """Parsed JSON body; None on HTTP 404 (the service answered: no such record)."""
        ...

    def post(self, url: str, params: Mapping[str, str], body: Any) -> Optional[Any]:
        """Parsed JSON body (object or list) of a JSON POST; None on HTTP 404."""
        ...


class TextClient(Protocol):
    def get_text(self, url: str, params: Mapping[str, str]) -> Optional[str]:
        """The body as text; None on HTTP 404."""
        ...


# (url, params) -> the endpoint kind the host profile knows (get, list, search, single).
Classify = Callable[[str, Mapping[str, str]], str]


def workers_of(client: Any) -> int:
    """How many requests a caller may have open on this client at once; 1 for a client without caps."""
    return max(1, int(getattr(client, "in_flight", 1) or 1))


class HttpClient:
    """urllib GET and POST under one host's shared limits, with retries and backoff. `sleep` is the wait used for
    backoff and Retry-After (the rate limiter has its own, set on the host); injectable for tests."""

    def __init__(self, host: HostState, headers: Mapping[str, str], base_params: Mapping[str, str],
                 classify: Classify, budget: bool = False, blocks_on_403: bool = False,
                 sleep: Callable[[float], None] = time.sleep, backoff_start: float = 1.0,
                 log_rate_headers: bool = False) -> None:
        self.host = host
        self.headers = dict(headers)
        self.base_params = dict(base_params)
        self.classify = classify
        self.budget = budget
        self.blocks_on_403 = blocks_on_403
        self.sleep = sleep
        self.backoff_start = backoff_start     # the first retry's wait, doubled after each try
        self.log_rate_headers = log_rate_headers

    @property
    def in_flight(self) -> int:
        return self.host.profile.in_flight

    def _refuse_early(self, url: str, kind: str) -> None:
        if self.host.blocked:
            raise Blocked(self.host.blocked)
        if self.budget and kind in ("list", "search") and self.host.budget.exhausted():
            reset = self.host.budget.reset
            raise BudgetExhausted(f"OpenAlex daily budget below {BUDGET_FLOOR:.0%}; list and search calls "
                                  f"wait for the reset ({reset or 'time unknown'}): {url}", reset)

    def _open(self, request: urllib.request.Request, kind: str, text: bool = False) -> Any:
        with self.host.slot(kind):
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp:
                    raw = resp.read()
                    headers = getattr(resp, "headers", None)
            except urllib.error.HTTPError as exc:
                if self.budget:
                    self.host.budget.update(exc.headers)
                raise
        if self.budget:
            self.host.budget.update(headers)
        if self.log_rate_headers and self.host.first_answer(kind):
            # What the service says its limits are, once per kind: the evidence when its 429s and its stated
            # limits disagree. Values of named headers only, never the URL.
            logger.info("net-limits %s %s: %s", self.host.profile.name, kind,
                        ", ".join(f"{name} {_header(headers, name)}" for name in RATE_HEADERS))
        # A web page or an Atom feed is read as text (UTF-8, unreadable bytes replaced); everything else is JSON.
        return raw.decode("utf-8", "replace") if text else json.loads(raw)

    def _full_url(self, url: str, params: Mapping[str, str]) -> str:
        query = urllib.parse.urlencode({**params, **self.base_params})
        return f"{url}?{query}" if query else url

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        request = urllib.request.Request(self._full_url(url, params), headers=self.headers)
        return cast(Optional[Dict[str, Any]], self._send(url, self.classify(url, params), request, (dict,)))

    def get_text(self, url: str, params: Mapping[str, str]) -> Optional[str]:
        """The body as text (an HTML page, an Atom feed); None on HTTP 404. Same limits, retries and errors as
        `get`."""
        request = urllib.request.Request(self._full_url(url, params), headers=self.headers)
        return cast(Optional[str], self._send(url, self.classify(url, params), request, (str,), text=True))

    def post(self, url: str, params: Mapping[str, str], body: Any) -> Optional[Any]:
        """POST `body` as JSON; the answer is a JSON object or list (Semantic Scholar's batch endpoint answers
        a list). Same lanes, rate, retries, 429 recovery and logging as `get`; None on HTTP 404."""
        headers = {**self.headers, "Content-Type": "application/json"}
        request = urllib.request.Request(self._full_url(url, params), data=json.dumps(body).encode("utf-8"),
                                         headers=headers, method="POST")
        return self._send(url, self.classify(url, params), request, (dict, list))

    def _send(self, url: str, kind: str, request: urllib.request.Request, shapes: tuple,
              text: bool = False) -> Optional[Any]:
        delay = self.backoff_start
        for attempt in range(RETRIES + 1):
            self._refuse_early(url, kind)
            try:
                body = self._open(request, kind, text)
                if not isinstance(body, shapes):
                    expected = "a JSON object" if shapes == (dict,) else "JSON"
                    raise NetworkError(f"a {type(body).__name__}, not {expected}, from {url}", outage=False)
                return body
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return None
                if exc.code == 403 and self.blocks_on_403:
                    self.host.blocked = f"HTTP 403 from {url}: {self.host.profile.name} has blocked zotwise; " \
                                        "no further calls to it this run"
                    logger.warning("net-blocked %s", self.host.blocked)
                    raise Blocked(self.host.blocked) from None
                if exc.code != 429 and exc.code < 500:
                    raise NetworkError(f"HTTP {exc.code} from {url}", outage=False, status=exc.code) from None
                problem = f"HTTP {exc.code}"
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                wait = float(retry_after) if retry_after and retry_after.isdigit() else delay
                if exc.code == 429:
                    lane = self.host.lane(kind)
                    self.host.halve(lane)
                    self.host.count_429(lane)
                    limiter = self.host.limiters[lane]
                    logger.warning("net-rate %s %s: 429, rate halved to %g req/s until %.0fs pass with no 429",
                                   self.host.profile.name, lane, limiter.rate, limiter.recover_after_s)
                if wait > RETRY_AFTER_CAP_S:
                    raise NetworkError(f"{problem} from {url} with Retry-After {retry_after}s, over the "
                                       f"{RETRY_AFTER_CAP_S}s cap", status=exc.code) from None
            except (http.client.InvalidURL, UnicodeError) as exc:
                # A URL that cannot be sent as built (a space, a character outside ASCII): no server was asked,
                # so retrying cannot help. The message names the path only: the query can carry the mailto value.
                path = urllib.parse.urlsplit(url).path
                raise NetworkError(f"{type(exc).__name__}: a request zotwise could not send to {path}",
                                   outage=False) from None
            except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
                # OSError covers timeouts, resets and SSL errors raised mid-read, not only at connect.
                problem, wait = f"{type(exc).__name__}: {exc}", delay
            if attempt == RETRIES:
                raise NetworkError(f"{problem} from {url} after {RETRIES + 1} tries",
                                   status=int(problem.split()[1]) if problem.startswith("HTTP ") else None)
            # The URL is logged without its query: the query can carry the mailto value.
            logger.warning("net-backoff %s from %s, retrying in %.0fs", problem, url, wait)
            self.sleep(wait)
            delay *= 2
        raise NetworkError(f"no answer from {url}")   # unreachable; keeps the return type honest
