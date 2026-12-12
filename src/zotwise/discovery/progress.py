"""Live progress lines for the discovery run's long steps: one line per feed as it finishes, a line every 100
items or 5 minutes during the preprint lookup and the enrichment, and the requests each step sent, per service.

The lines go through `say`, so --quiet hides them and the run log (which the app's job view shows) keeps them.
"""

import time
from typing import Callable, Dict, Mapping, Optional, TextIO

from ..console import say
from ..net.hosts import requests_by_service

EVERY_ITEMS = 100
EVERY_SECONDS = 300.0


def duration(seconds: float) -> str:
    """"42 s", "12 min", "2 h 5 min"."""
    if seconds < 60:
        return f"{seconds:.0f} s"
    minutes = int(round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")


def left(seconds: float) -> str:
    """The time-left clause: rough on purpose, as the rate drifts with the services."""
    if seconds < 60:
        return "under a minute left"
    if seconds < 90 * 60:
        return f"about {int(round(seconds / 60))} min left"
    return f"about {int(round(seconds / 3600))} h left"


def requests_text(counts: Mapping[str, int]) -> str:
    """"crossref 2,310, arxiv 24, biorxiv 310": the services in name order, those with no request left out."""
    return ", ".join(f"{name} {n:,}" for name, n in sorted(counts.items()) if n) or "none"


def since(before: Mapping[str, int], now: Optional[Mapping[str, int]] = None) -> Dict[str, int]:
    """The requests sent since the reading `before`, per service."""
    now = requests_by_service() if now is None else now
    return {k: v - before.get(k, 0) for k, v in now.items() if v - before.get(k, 0)}


def feed_line(name: str, items: int, new: int, requests: int, seconds: float) -> str:
    return f"{name} feed done: {items:,} items, {new:,} new, {requests:,} requests, {duration(seconds)}"


def step_line(label: str, counts: Mapping[str, int], seconds: float) -> str:
    return f"{label} done in {duration(seconds)}; requests {requests_text(counts)}"


class Ticker:
    """Prints `label done of total verb, found found; requests ...; about N left` when the count passes a
    multiple of EVERY_ITEMS, or EVERY_SECONDS after the last line, whichever comes first."""

    def __init__(self, label: str, verb: str, total: int, out: Optional[TextIO] = None,
                 clock: Callable[[], float] = time.monotonic,
                 reading: Callable[[], Dict[str, int]] = requests_by_service) -> None:
        self.label, self.verb, self.total, self.out = label, verb, total, out
        self.clock, self.reading = clock, reading
        self.start = self.last_at = clock()
        self.before = reading()
        self.last_done = 0

    def tick(self, done: int, found: int) -> None:
        now = self.clock()
        crossed = done // EVERY_ITEMS > self.last_done // EVERY_ITEMS
        if done <= self.last_done or done >= self.total or not (crossed or now - self.last_at >= EVERY_SECONDS):
            return
        self.last_done, self.last_at = done, now
        say(self.line(done, found, now), self.out)

    def line(self, done: int, found: int, now: float) -> str:
        rate = (now - self.start) / done if done else 0.0
        return (f"{self.label} {done:,} of {self.total:,} {self.verb}, {found:,} found; requests "
                f"{requests_text(since(self.before, self.reading()))}; {left(rate * (self.total - done))}")

    def done_line(self) -> str:
        return step_line(self.label, since(self.before, self.reading()), self.clock() - self.start)


__all__ = ["EVERY_ITEMS", "EVERY_SECONDS", "Ticker", "duration", "feed_line", "left", "requests_text", "since",
           "step_line"]
