"""Subscription-only runs: no Batch API and no other paid API request, whatever config.toml says.

A run the control layer starts without Batch API permission (every start from a chat, and app starts without the
Batch API box ticked) carries `ZOTWISE_SUBSCRIPTION_ONLY=1` in its environment. The variable is inherited by
everything the run starts, the scripts and their zotwise runs included, and has two effects:

- `load_config` reads every route key as "subscription" and every usage-limit fallback as "none", so a config
  that moves a step to the Batch API, or falls back to it at a usage limit, runs on the subscription instead;
- the Anthropic API key is never read from the Keychain, so any request that would cost money stops at once with
  one line, before anything is sent.

The `--route subscription` a start also adds keeps its command line honest about the route; this is what makes it
hold for the routes no option reaches (the fallbacks, and the scheduled runs' own steps).
"""

from dataclasses import replace
from typing import Any

from .legacy_names import env_value

__all__ = ["ENV", "OFF_LINE", "active", "apply"]

ENV = "ZOTWISE_SUBSCRIPTION_ONLY"
OFF_LINE = ("paid API requests are off for this run: it was started without Batch API permission "
            "(start it from the app with the Batch API allowed, or from the terminal)")


def active() -> bool:
    return env_value(ENV) == "1"


def apply(cfg: Any) -> Any:
    """The config as a subscription-only run reads it; unchanged when the variable is not set."""
    if not active():
        return cfg
    return replace(cfg, extract_route="subscription", summary_route="subscription", equations_route="subscription",
                   extract_fallback="none", summary_fallback="none", equations_fallback="none",
                   triage_mode="subscription", triage_fallback="none")
