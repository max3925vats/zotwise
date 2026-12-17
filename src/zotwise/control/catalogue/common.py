"""Parameters several catalogue entries share, worded once."""

from typing import Tuple

from ...config import EFFORTS
from ..model import p
from ..params import Param

__all__ = ["COLLECTION", "EFFORT", "FIVE_HOUR", "ITEMS", "KEYS_POS", "MODEL", "NAME", "NO_FALLBACK", "ROUTE",
           "SKILL_DIR", "USD", "USD_ROUTE", "WEEKLY", "WORKERS", "limit", "session_params"]

ITEMS = p("items", "key", "Only these Zotero item keys (8 letters or digits each).", "--items", many=True)
KEYS_POS = p("keys", "key", "The Zotero item keys (8 letters or digits each).", required=True, many=True)
COLLECTION = p("collection", "text", "Only items in this Zotero collection or its sub-collections.",
               "--collection")
MODEL = p("model", "model", "The model for this run only (a full model id); default from config.toml.", "--model")
EFFORT = p("effort", "enum", "The effort for this run only; default from config.toml.", "--effort",
           choices=tuple(EFFORTS))
WORKERS = p("workers", "int", "Sessions at once, 1 to 8; default session_workers.", "--workers", minimum=1,
            maximum=8)
FIVE_HOUR = p("five_hour_max", "float", "No new session at or over this 5-hour usage percent; default the "
              "task's cap.", "--five-hour-max", minimum=0, maximum=100)
WEEKLY = p("weekly_max", "float", "No new session at or over this weekly usage percent; default the task's cap.",
           "--weekly-max", minimum=0, maximum=100)
ROUTE = p("route", "enum", "subscription (default) or batch_api; the Batch API costs money and is started from "
          "the app only.", "--route", choices=("subscription", "batch_api"))
USD = p("usd_total", "float", "Batch API spend, on its route or a fallback (one this start chooses, or the "
        "step's fallback in config.toml): at most this many US dollars in this run.", "--usd-total",
        minimum=0.01, maximum=500, prefill="api_usd_cap_per_run")
# The same cap for a run that has no fallback (trials and experiment arms): its dollars go on its route alone.
USD_ROUTE = p("usd_total", "float", "Batch API spend on its route: at most this many US dollars in this run.",
              "--usd-total", minimum=0.01, maximum=500, prefill="api_usd_cap_per_run")
NO_FALLBACK = p("no_fallback", "bool", "This run only: send refused items to no fallback model.", "--no-fallback")
NAME = p("name", "name", "The run's name: letters, digits, dots, dashes, underscores.", "--name", required=True)
SKILL_DIR = p("skill_dir", "path", "Another skill folder for this run.", "--skill-dir")


def limit(cap: str, what: str) -> Param:
    """The size parameter a start must give, bounded by the [control] cap."""
    return p("limit", "int", f"How many {what} this start may take (required; at most the [control] {cap}).",
             "--limit", minimum=1, cap=cap)


def session_params() -> Tuple[Param, ...]:
    """Model, effort, workers and the two usage caps, as every model action takes them."""
    return (MODEL, EFFORT, WORKERS, FIVE_HOUR, WEEKLY)
