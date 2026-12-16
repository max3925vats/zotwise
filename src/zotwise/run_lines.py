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


def _age(seconds: float) -> str:
    """"just now", "5 min ago", "2 h ago", "3 days ago"."""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 48 * 3600:
        return f"{int(round(seconds / 3600))} h ago"
    return f"{int(seconds // 86400)} days ago"


def usage_line(data_dir: Optional[Path], now: Optional[float] = None) -> Optional[str]:
    """`Usage now: 5-hour X%, weekly Y% (log last written 5 min ago)`, as the scripts read it; None with no data folder.

    The reading is the newest session log's last usage event, which may be hours old when this run started no
    session. The event carries no time of its own and a log keeps being written after its last usage event, so
    the line says what is known, when the log was last written, and not that the figures were read then."""
    if data_dir is None:
        return None
    at = time.time() if now is None else now
    r = reading(Path(data_dir), at)
    if not r["found"]:
        return "Usage now: no reading found"
    line = f"Usage now: 5-hour {r['five_hour']['pct']:g}%, weekly {r['seven_day']['pct']:g}%"
    try:
        line += f" (log last written {_age(max(at - Path(r['log']).stat().st_mtime, 0.0))})"
    except OSError:
        pass        # the log went away since it was read: the figures stand without an age
    return line


def result_line(what: str, data_dir: Optional[Path] = None, route: str = "subscription") -> str:
    """The one line --quiet prints at the end: `done: <what>` and, after subscription sessions, the usage now
    (`done: 12 ok, 1 failed; 5-hour 42%, weekly 61%`)."""
    usage = usage_line(data_dir) if route != "batch_api" else None
    if usage is not None and usage.startswith("Usage now: ") and "no reading" not in usage:
        return f"done: {what}; {usage[len('Usage now: '):]}"
    return f"done: {what}"
