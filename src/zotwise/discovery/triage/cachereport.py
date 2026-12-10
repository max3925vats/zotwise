"""Cache accounting in the triage report and the trial note.

Per route and configuration: requests (Batch API requests, or subscription sessions), the cache hit rate
(requests with any cache read, and the share of input tokens read from cache) and the cost split into uncached
input, cache writes, cache reads and output, each kind at its own rate and all at Batch API prices. A zero hit
rate over ZERO_HIT_MIN or more requests gets one line of its own: the cached prefix may be too short or changing.
"""

from typing import Dict, List, Optional

from .prices import CACHE_WRITE_MULTIPLIER, KINDS, UnknownModel, cost_split
from .store import CacheStats

ZERO_HIT_MIN = 20


def input_share(stats: CacheStats) -> Optional[float]:
    """Share of input tokens read from cache; None with no input."""
    total = stats.usage.tokens_in
    return stats.usage.cache_read_input_tokens / total if total else None


def split(model: str, stats: CacheStats, write_multiplier: float = CACHE_WRITE_MULTIPLIER) -> Optional[Dict[str, float]]:
    """Dollars per kind at Batch API prices; None when the model has no price. `write_multiplier` prices cache
    writes the usage does not split by cache (prices.write_multiplier_for the route)."""
    try:
        return cost_split(model, stats.usage.as_dict(), write_multiplier=write_multiplier)
    except UnknownModel:
        return None


def hit_text(stats: CacheStats) -> str:
    if not stats.requests:
        return "no requests"
    share = input_share(stats)
    return (f"cache hits {stats.with_read} of {stats.requests} requests "
            f"({100 * stats.with_read / stats.requests:.0f}%), "
            + (f"{100 * share:.0f}% of input tokens read from cache" if share is not None else "no input tokens"))


def zero_hit_line(label: str, stats: CacheStats) -> str:
    """The one line for no cache hits over ZERO_HIT_MIN or more requests; empty otherwise."""
    if stats.requests >= ZERO_HIT_MIN and stats.with_read == 0:
        return (f"{label}: no cache hits over {stats.requests} requests (the cached prefix may be too short or "
                "changing)")
    return ""


def cache_lines(label: str, model: str, stats: CacheStats,
                write_multiplier: float = CACHE_WRITE_MULTIPLIER) -> List[str]:
    """The report lines for one route and configuration."""
    dollars = split(model, stats, write_multiplier)
    money = ("cost at Batch API prices $" + f"{sum(dollars.values()):.2f}: "
             + ", ".join(f"{k} ${dollars[k]:.2f}" for k in KINDS)) if dollars is not None else "no price"
    lines = [f"{label}: {stats.requests} requests, {hit_text(stats)}; {money}"]
    zero = zero_hit_line(label, stats)
    return lines + ([zero] if zero else [])
