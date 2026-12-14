"""The two lines every run of model work prints: one before the first session (what will run and within which
limits) and one at the end (the subscription usage after it), so a run is never started or ended blind."""

import time
from pathlib import Path
from typing import Optional

from . import sessions
from .usage import Thresholds, reading

__all__ = ["result_line", "start_line", "usage_line"]


def start_line(model: str, effort: Optional[str], route: str = "subscription", usd_cap: Optional[float] = None,
               workers: Optional[int] = None) -> str:
    """`Start: model M, effort E, route R, N workers; caps 5-hour X%, weekly Y%` (USD on the Batch API).

    Workers and caps come from the run's session settings, which the command configured from config.toml
    and its own flags before calling this; `workers` overrides for a run that sizes its pool itself."""
    s = sessions.current()
    n = s.workers if workers is None else workers
    head = f"Start: model {model}" + (f", effort {effort}" if effort else "") + f", route {route}, " \
           f"{n} worker{'s' if n != 1 else ''}"
    if route == "batch_api":
        return head + (f"; USD cap ${usd_cap:g}" if usd_cap is not None else "; no USD cap set")
    rule = s.thresholds or Thresholds()
    if rule.off:
        return head + "; usage caps off"
    caps = f"; caps 5-hour {rule.five_hour_max:g}%, weekly {rule.weekly_max:g}%"
    # A dollar cap on the subscription route is the fallback's: the run can still spend, after a real usage limit.
    return head + caps + (f"; Batch API fallback after a real usage limit, USD cap ${usd_cap:g}"
                          if usd_cap is not None else "")


def usage_line(data_dir: Optional[Path], now: Optional[float] = None) -> Optional[str]:
    """`Usage now: 5-hour X%, weekly Y%`, read as the scripts read it; None with no data folder."""
    if data_dir is None:
        return None
    r = reading(Path(data_dir), time.time() if now is None else now)
    if not r["found"]:
        return "Usage now: no reading found"
    return f"Usage now: 5-hour {r['five_hour']['pct']:g}%, weekly {r['seven_day']['pct']:g}%"


def result_line(what: str, data_dir: Optional[Path] = None, route: str = "subscription") -> str:
    """The one line --quiet prints at the end: `done: <what>` and, after subscription sessions, the usage now
    (`done: 12 ok, 1 failed; 5-hour 42%, weekly 61%`)."""
    usage = usage_line(data_dir) if route != "batch_api" else None
    if usage is not None and usage.startswith("Usage now: ") and "no reading" not in usage:
        return f"done: {what}; {usage[len('Usage now: '):]}"
    return f"done: {what}"
