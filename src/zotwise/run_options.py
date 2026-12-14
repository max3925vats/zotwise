"""`--model` and `--effort` for one run only, shared by ingest, consolidate and summaries. config.toml stays the
default and is never written."""

import argparse
from dataclasses import replace
from typing import Any, Dict, List, Optional

from .config import EFFORTS

__all__ = ["MAX_WORKERS", "add_caps_options", "add_poll_option", "with_poll", "add_fallback_option", "add_model_options", "add_route_options", "add_session_options", "override_lines",
           "route_options", "session_options"]


def add_model_options(parser: argparse.ArgumentParser, what: str = "model") -> None:
    """The two options, with the same allowed effort levels as config.toml (argparse refuses any other)."""
    parser.add_argument("--model", help=f"{what} for this run only (a full model ID)")
    parser.add_argument("--effort", choices=EFFORTS, help="effort for this run only")


def override_lines(model: Optional[str], effort: Optional[str], configured_model: Optional[str],
                   configured_effort: Optional[str]) -> List[str]:
    """Say when this run's model or effort is not the configured one.

    A value of None means the option was not given (some callers pass the raw option, not the resolved value),
    so it says nothing: the run uses config.toml's value."""
    return [f"  {what} {got} for this run only (config.toml: {conf})"
            for what, got, conf in (("model", model, configured_model), ("effort", effort, configured_effort))
            if got is not None and conf is not None and got != conf]


# The most sessions one run starts at once, whichever spelling: more only spends the usage windows faster.
MAX_WORKERS = 8


def _workers(text: str) -> int:
    value = int(text)
    if not 1 <= value <= MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_WORKERS}")
    return value


def _percent(text: str) -> float:
    value = float(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be a percent from 0 to 100")
    return value


def add_session_options(parser: argparse.ArgumentParser) -> None:
    """Sessions at once for this run, over config's `session_workers`, and the usage caps at or over which no new
    session starts, over the task's `[usage]` caps (the scripts pass their own down)."""
    parser.add_argument("--workers", type=_workers, metavar="N", help="sessions at once (default session_workers)")
    add_caps_options(parser)


def add_caps_options(parser: argparse.ArgumentParser) -> None:
    """The task's usage caps for this run only (consolidate takes these without --workers)."""
    parser.add_argument("--five-hour-max", type=_percent, metavar="PCT",
                        help="no new session at or over this 5-hour usage %% [the task's cap]; 100 with -W 100: "
                             "no check")
    parser.add_argument("--weekly-max", type=_percent, metavar="PCT",
                        help="no new session at or over this weekly usage %% [the task's cap]; 100 with -H 100: "
                             "no check")


def session_options(args: argparse.Namespace) -> Dict[str, Any]:
    """The three as keyword arguments (workers, five_hour_max, weekly_max)."""
    return {"workers": args.workers, "five_hour_max": args.five_hour_max, "weekly_max": args.weekly_max}


def usd_amount(text: str) -> float:
    """A dollar amount for --usd-total: 0 or more."""
    value = float(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value




def add_route_options(parser: argparse.ArgumentParser, key: str) -> None:
    """The route for this run, over config's `key`, and the Batch API cap."""
    parser.add_argument("--route", choices=("subscription", "batch_api"),
                        help=f"subscription sessions or the Batch API (default {key}); batch_api costs money")
    parser.add_argument("--usd-total", type=usd_amount, metavar="X",
                        help="batch_api: spend at most X US dollars this run (when lower than api_usd_cap_per_run)")
    add_poll_option(parser)


def add_fallback_option(parser: argparse.ArgumentParser, key: str) -> None:
    """--no-fallback, this run only: refused items go to no model of the step's refusal list (`key`)."""
    parser.add_argument("--no-fallback", action="store_true",
                        help=f"this run only: send refused items to no model of {key} (off by default anyway)")


def _minutes(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def add_poll_option(parser: argparse.ArgumentParser) -> None:
    """--poll-minutes, this run only: how often a submitted Batch API batch is checked."""
    parser.add_argument("--poll-minutes", type=_minutes, metavar="N",
                        help="batch_api: check a submitted batch every N minutes this run [api_batch_poll_minutes]")


def with_poll(cfg: Any, args: argparse.Namespace) -> Any:
    """The config with this run's --poll-minutes, when given."""
    minutes = getattr(args, "poll_minutes", None)
    return cfg if minutes is None else replace(cfg, api_batch_poll_minutes=minutes)


def route_options(args: argparse.Namespace) -> Dict[str, Any]:
    return {"route": args.route, "usd_total": args.usd_total}
