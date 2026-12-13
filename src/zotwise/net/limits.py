"""Per-host rate limiter, in-flight cap, and an ordered thread pool map.

The limiter spaces requests by at least 1/rate seconds across every thread that shares it (a token
bucket holding one token, so there is never a burst above the rate). The in-flight cap is a semaphore.
Clock and sleep are injectable, so tests can run the limiter under threads without waiting.

A 429 halves the rate; after a quiet stretch with no further 429 (RECOVER_AFTER_S unless the host sets its own)
the rate doubles, one step per quiet stretch, back up to the rate the limiter started with. A service that 429s
now and then (Crossref does, well below its published polite rate) so slows down for a while instead of for the
rest of the run.
Halving stops at a share of the start rate (MIN_SHARE unless the host sets its own): with 429s arriving more
often than the quiet stretch, a rate with no floor would ratchet down for good.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Callable, Dict, Generic, Iterator, List, Sequence, TypeVar

logger = logging.getLogger(__name__)

RECOVER_AFTER_S = 60.0      # default quiet stretch with no 429, after which a halved rate doubles (up to its start)
MIN_SHARE = 1 / 8           # default floor: a 429 never takes a rate below this share of its start rate

T = TypeVar("T")
R = TypeVar("R")


class RateLimiter:
    """At most `rate` requests per second in total, however many threads call `wait`."""

    def __init__(self, rate: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, name: str = "",
                 recover_after_s: float = RECOVER_AFTER_S, min_share: float = MIN_SHARE) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        if recover_after_s <= 0 or not 0 < min_share <= 1:
            raise ValueError("recover_after_s must be positive and min_share in (0, 1]")
        self.recover_after_s = recover_after_s
        self.min_share = min_share
        self._rate = rate
        self._base = rate
        self._changed = float("-inf")      # when the rate was last halved or raised
        self.name = name
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = float("-inf")

    @property
    def rate(self) -> float:
        return self._rate

    @property
    def base(self) -> float:
        return self._base

    def halve(self) -> None:
        """After a 429: half the rate (not below `min_share` of the start), until a quiet stretch
        (`recover_after_s`) raises it again."""
        with self._lock:
            now = self._clock()
            self._recover(now)          # an idle lane first catches up on the quiet stretches it missed
            self._rate = max(self._rate / 2, self._base * self.min_share)
            self._changed = now

    def _recover(self, now: float) -> None:
        """Called under the lock: one doubling per whole quiet stretch since the last change, up to the start
        rate (a lane unused for a while catches up on every stretch at once)."""
        if self._rate >= self._base or now - self._changed < self.recover_after_s:
            return
        quiet = now - self._changed
        steps = int(quiet // self.recover_after_s)
        self._rate = min(self._base, self._rate * 2 ** min(steps, 32))
        self._changed = now
        logger.info("net-rate %s: no 429 for %.0fs, rate back up to %g req/s", self.name or "host", quiet,
                    self._rate)

    def wait(self) -> float:
        """Reserve the next free slot, then sleep until it. Returns the slot's time.

        The slot is reserved under the lock but the sleep happens outside it, so threads queue up in
        slot order instead of serialising on the lock.
        """
        with self._lock:
            now = self._clock()
            self._recover(now)
            slot = max(now, self._next)
            self._next = slot + 1.0 / self._rate
        if slot > now:
            self._sleep(slot - now)
        return slot


class InFlightCap:
    """At most `cap` requests open at once. A thin, named wrapper over a bounded semaphore."""

    def __init__(self, cap: int) -> None:
        if cap < 1:
            raise ValueError("cap must be at least 1")
        self.cap = cap
        self._sem = threading.BoundedSemaphore(cap)

    @contextmanager
    def held(self) -> Iterator[None]:
        self._sem.acquire()
        try:
            yield
        finally:
            self._sem.release()


def map_ordered(fn: Callable[[T], R], items: Sequence[T], workers: int) -> List[R]:
    """`fn` over `items` on up to `workers` threads; results in input order.

    An exception from `fn` is raised here, for the first item (in input order) that raised. Callers that
    want per-item failures wrap `fn` to return them instead. One worker runs in the calling thread, so a
    sequential client behaves exactly as a plain loop.
    """
    if workers <= 1 or len(items) <= 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(fn, items))


class Prefetch(Generic[T, R]):
    """`fn` over `items`, fetched a window of `workers` items at a time on threads, read back by index.

    For a loop that handles results one by one in input order and may stop early: the window containing
    index i is fetched the first time i is read, so a stop wastes at most `workers - 1` calls. Results are
    kept in input order, so whatever the loop writes is the same as a sequential loop would write.
    """

    def __init__(self, fn: Callable[[T], R], items: Sequence[T], workers: int) -> None:
        self._fn = fn
        self._items = items
        self._workers = max(1, workers)
        self._done: Dict[int, R] = {}

    def __getitem__(self, index: int) -> R:
        if index not in self._done:
            window = self._items[index:index + self._workers]
            for offset, result in enumerate(map_ordered(self._fn, window, self._workers)):
                self._done[index + offset] = result
        return self._done.pop(index)
