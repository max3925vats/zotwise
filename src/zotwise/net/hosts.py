"""Host profiles (the rates zotwise uses) and the process-wide state of each host.

Rates live in code, not config, each below the service's published limit. A profile has one or more lanes
(endpoint kinds with their own rate and in-flight cap) and a cap on requests in flight to the host in
total. State is per process: every client of a host shares its limiters, so the caps are totals across
threads and clients. A 429's halving lasts until a quiet stretch (limits.RECOVER_AFTER_S) raises the
rate again; a Crossref block lasts for the rest of the run.
"""

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import Message
from typing import Callable, Dict, Iterator, Mapping, Optional, Union

from .limits import InFlightCap, RateLimiter

BUDGET_FLOOR = 0.10     # below this share of the day's OpenAlex budget, list and search calls stop


@dataclass(frozen=True)
class Lane:
    rate: float          # requests per second
    in_flight: int


@dataclass(frozen=True)
class HostProfile:
    """`kinds` maps each endpoint kind a client may send (get, list, search, single) to a lane name."""

    name: str
    lanes: Mapping[str, Lane]
    kinds: Mapping[str, str]
    in_flight: int


def _one_lane(name: str, rate: float, cap: int, kinds: tuple) -> HostProfile:
    return HostProfile(name, {"all": Lane(rate, cap)}, {k: "all" for k in kinds}, cap)


_OA_KINDS = ("get", "list", "search")
# The rates zotwise uses, each below the service's published limit (OpenAlex with a key allows 30 req/s).
OPENALEX_WITH_KEY = _one_lane("openalex", 10.0, 4, _OA_KINDS)
OPENALEX_NO_KEY = _one_lane("openalex-nokey", 2.0, 1, _OA_KINDS)
# Crossref: single records and lists have their own rates, and share one cap of 3 in flight. Lists (title
# searches, PII filters) one at a time at 1 req/s: at 2 req/s with 2 in flight they drew about 40 429s an hour.
CROSSREF_POLITE = HostProfile("crossref", {"single": Lane(8.0, 3), "list": Lane(1.0, 1)},
                              {"single": "single", "list": "list"}, 3)
CROSSREF_PUBLIC = HostProfile("crossref-public", {"single": Lane(2.0, 1), "list": Lane(0.5, 1)},
                              {"single": "single", "list": "list"}, 1)
EUROPE_PMC = _one_lane("europepmc", 1.0, 1, _OA_KINDS)
SEMANTIC_SCHOLAR = _one_lane("semanticscholar", 1.0, 1, _OA_KINDS)
# DataCite: single DOI lookups for DOIs Crossref does not register (arXiv, Zenodo, some preprints), well under
# its published limit.
DATACITE = _one_lane("datacite", 2.0, 1, ("get",))
# arXiv's API asks for no more than one request every three seconds, one at a time.
ARXIV_API = _one_lane("arxiv", 1.0 / 3.0, 1, ("get",))
# bioRxiv and medRxiv's API: one published-version lookup at a time.
BIORXIV_API = _one_lane("biorxiv", 1.0, 1, ("get",))
PAGE_RATE = 1.0           # article pages: at most one request a second to each publisher host


def page_profile(hostname: str) -> HostProfile:
    """One publisher host's article pages: its own limiter, so each host gets PAGE_RATE on its own."""
    return _one_lane(f"page:{hostname}", PAGE_RATE, 1, ("get",))


@dataclass
class Budget:
    """OpenAlex's daily budget as its last response reported it. Unknown (None) until a call is made."""

    limit: Optional[float] = None
    remaining: Optional[float] = None
    reset: Optional[str] = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # An HTTPError carries its headers as an email Message, which has the same .get.
    def update(self, headers: Optional[Union[Mapping[str, str], Message]]) -> None:
        if not headers:
            return
        values = {name: headers.get(f"X-RateLimit-{name}") for name in ("Limit", "Remaining", "Reset")}
        with self._lock:
            for name, attr in (("Limit", "limit"), ("Remaining", "remaining")):
                try:
                    value = values[name]
                    if value is not None:
                        setattr(self, attr, float(value))
                except ValueError:
                    pass   # an unparseable header leaves the last known value
            if values["Reset"] is not None:
                self.reset = str(values["Reset"])

    def exhausted(self) -> bool:
        with self._lock:
            return (self.limit is not None and self.remaining is not None and self.limit > 0
                    and self.remaining < BUDGET_FLOOR * self.limit)


class HostState:
    """The limiters of one host, shared by every client of it in this process."""

    def __init__(self, profile: HostProfile, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.profile = profile
        self.limiters: Dict[str, RateLimiter] = {n: RateLimiter(lane.rate, clock, sleep, f"{profile.name} {n}")
                                                 for n, lane in profile.lanes.items()}
        self.lane_caps: Dict[str, InFlightCap] = {n: InFlightCap(lane.in_flight) for n, lane in profile.lanes.items()}
        self.host_cap = InFlightCap(profile.in_flight)
        self.budget = Budget()
        self.blocked: Optional[str] = None
        self.sent = 0                     # requests given a slot, for the run's per-service counts
        self._sent_lock = threading.Lock()

    def lane(self, kind: str) -> str:
        return self.profile.kinds[kind]

    @contextmanager
    def slot(self, kind: str) -> Iterator[None]:
        """Hold one request's place: its lane's cap, then the host's, then its turn under the rate.

        The lane cap comes first so a request waiting on a full lane never sits on a host slot that a
        request of another kind could use.
        """
        lane = self.lane(kind)
        with self.lane_caps[lane].held(), self.host_cap.held():
            self.limiters[lane].wait()
            with self._sent_lock:
                self.sent += 1
            yield

    def halve(self, lane: Optional[str] = None) -> None:
        """After a 429: halve that lane's rate (every lane when none is named). Only the lane that was refused
        slows down: Crossref's 429s come from list queries, and halving the single-record lane with them left the
        DOI checks crawling."""
        for name, limiter in self.limiters.items():
            if lane is None or name == lane:
                limiter.halve()


class _Registry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hosts: Dict[str, HostState] = {}
        self.clock: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], None] = time.sleep

    def get(self, profile: HostProfile) -> HostState:
        with self._lock:
            state = self._hosts.get(profile.name)
            if state is None or state.profile != profile:
                state = self._hosts[profile.name] = HostState(profile, self.clock, self.sleep)
            return state

    def reset(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        with self._lock:
            self._hosts.clear()
            self.clock, self.sleep = clock, sleep


# The one process-wide registry: the caps are totals across all of a host's clients.
_REGISTRY = _Registry()


def host(profile: HostProfile) -> HostState:
    return _REGISTRY.get(profile)


def service_of(name: str) -> str:
    """A host profile's name as the progress lines say it: one name per service, whatever key or pool it used,
    and every publisher's article pages together."""
    if name.startswith("page:"):
        return "pages"
    return name.split("-", 1)[0]


def requests_by_service() -> Dict[str, int]:
    """Requests sent so far in this process, per service; a step's own are the difference of two readings."""
    out: Dict[str, int] = {}
    with _REGISTRY._lock:
        states = list(_REGISTRY._hosts.values())
    for state in states:
        if state.sent:
            name = service_of(state.profile.name)
            out[name] = out.get(name, 0) + state.sent
    return out


def reset_hosts(clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
    """Forget every host's state (tests; a new process starts clean anyway)."""
    _REGISTRY.reset(clock, sleep)
