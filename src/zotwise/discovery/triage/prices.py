"""Claude API prices for triage cost estimates, updated by hand when list prices change.

US dollars per million tokens, list prices of 2026-11 (Opus 5.6 of 2026-12). The Batch API bills half of every
one of them. Cache writes bill 1.25 times the input price for the 5-minute cache and 2 times for the 1-hour cache,
which Batch API requests ask for (the subscription route is unchanged). A usage record that splits
its writes by cache (`cache_creation.ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`, kept as
`cache_creation_5m_input_tokens` and `cache_creation_1h_input_tokens`) is priced per cache; writes it does not
split are priced at the route's multiplier (write_multiplier_for). Five models: Sonnet 5.5, Opus 5.6, Opus 5.5,
Opus 5 and Haiku 5.5. A cache read costs 10 percent of the input price on Opus 5 and Haiku 5.5, 5 percent on the
other three.

MIN_CACHEABLE_TOKENS: below this many tokens a prefix marked with `cache_control` is silently not cached (no
error, no cache write). 512 for all five models (Anthropic's prompt caching docs; Opus 5.6 added
2026-12).

MIN_CLAUDE_CODE: the oldest Claude Code that runs a model, for `zotwise doctor`. Kept here so a new model's
numbers are all entered in one file. A model left out has no known minimum.
"""

from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

BATCH_DISCOUNT = 0.5
CACHE_WRITE_MULTIPLIER = 1.25        # 5-minute cache writes
CACHE_WRITE_MULTIPLIER_1H = 2.0      # 1-hour cache writes
WRITES_5M, WRITES_1H = "cache_creation_5m_input_tokens", "cache_creation_1h_input_tokens"


def write_multiplier_for(route: str) -> float:
    """Unsplit cache writes: the Batch API asks for the 1-hour cache, a subscription session gets Claude Code's."""
    return CACHE_WRITE_MULTIPLIER_1H if route == "batch_api" else CACHE_WRITE_MULTIPLIER


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float


PRICES: Dict[str, Price] = {
    "claude-sonnet-5-5": Price(input=2.00, output=10.00, cache_read=0.10),
    "claude-opus-5-6": Price(input=4.00, output=20.00, cache_read=0.20),
    "claude-opus-5-5": Price(input=4.00, output=20.00, cache_read=0.20),
    "claude-opus-5": Price(input=5.00, output=25.00, cache_read=0.50),
    "claude-haiku-5-5": Price(input=0.10, output=0.50, cache_read=0.01),
}


MIN_CACHEABLE_TOKENS: Dict[str, int] = {"claude-sonnet-5-5": 512, "claude-opus-5-6": 512, "claude-opus-5-5": 512,
                                        "claude-opus-5": 512, "claude-haiku-5-5": 512}
# Numbers, not text: as text, 2.1.1000 would sort before 2.1.354.
MIN_CLAUDE_CODE: Dict[str, Tuple[int, int, int]] = {"claude-opus-5-6": (2, 1, 354)}
KINDS = ("uncached input", "cache writes", "cache reads", "output")


class UnknownModel(KeyError):
    """No price for this model: a Batch API run refuses rather than guess its cost."""


def price_for(model: str) -> Price:
    try:
        return PRICES[model]
    except KeyError:
        raise UnknownModel(f"no price for {model!r} in triage/prices.py; known: {', '.join(PRICES)}") from None


def cost_split(model: str, usage: Mapping[str, Optional[float]], batch: bool = True,
               write_multiplier: float = CACHE_WRITE_MULTIPLIER) -> Dict[str, float]:
    """Dollars per kind (KINDS) for one usage record (input_tokens, cache_creation_input_tokens,
    cache_read_input_tokens, output_tokens; a missing field counts 0), each at its own rate. Cache writes the
    record splits (WRITES_5M, WRITES_1H) are priced per cache, the rest at `write_multiplier`. `batch` applies the
    Batch API's half price to every kind."""
    p = price_for(model)
    n = {k: float(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                "cache_read_input_tokens", "output_tokens", WRITES_5M, WRITES_1H)}
    scale = (BATCH_DISCOUNT if batch else 1.0) / 1_000_000
    unsplit = max(0.0, n["cache_creation_input_tokens"] - n[WRITES_5M] - n[WRITES_1H])
    writes = (n[WRITES_5M] * CACHE_WRITE_MULTIPLIER + n[WRITES_1H] * CACHE_WRITE_MULTIPLIER_1H
              + unsplit * write_multiplier)
    return {"uncached input": n["input_tokens"] * p.input * scale,
            "cache writes": writes * p.input * scale,
            "cache reads": n["cache_read_input_tokens"] * p.cache_read * scale,
            "output": n["output_tokens"] * p.output * scale}


def cost(model: str, usage: Mapping[str, Optional[float]], batch: bool = True,
         write_multiplier: float = CACHE_WRITE_MULTIPLIER) -> float:
    """Total dollars for one usage record: the sum of cost_split."""
    return sum(cost_split(model, usage, batch, write_multiplier).values())


def min_cacheable(model: str) -> Optional[int]:
    """The model's minimum cacheable prefix in tokens; None when unknown (nothing is then said about it)."""
    return MIN_CACHEABLE_TOKENS.get(model)
