"""Parse the `[discovery_run]` table of config.toml: the discovery run's day and time.

Each key may be left empty, and an empty one follows the weekly run: the day is two days before the weekly run's
day, the time 06:00. With the weekly run's defaults (Tuesday 18:30) that is Sunday 06:00, the time the run had
before it was a setting, so a config that sets neither key runs as before. Why two days before at 06:00: the note
lands about two and a half days ahead of the weekly run, so what is saved from it is ingested by that run; triage
uses the end of the weekly usage window, which the weekly run (just after the reset) leaves; and the two starts
stay 42 to 66 hours apart whatever the weekly time, against a discovery run that can wait up to 2 hours for a lock
and up to 6 hours for the 5-hour window.

Read by `load_config`, by scripts/discovery_report.py (the launchd schedule), by doctor and by the control status.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .weekly_settings import WEEKDAYS, WeeklyRun

__all__ = ["CLOSE_HOURS", "DiscoveryRun", "DiscoveryRunError", "parse_discovery_run", "too_close"]

_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
KEYS = ("weekday", "time")
FOLLOW_DAYS_BEFORE = 2
FOLLOW_TIME = "06:00"
# Starts closer than this, either way round the week, get a warning: the locks still keep the runs apart.
CLOSE_HOURS = 12
FROM_CONFIG = "config"
FROM_WEEKLY = "weekly run"


class DiscoveryRunError(ValueError):
    """A `[discovery_run]` value is malformed or unknown."""


@dataclass(frozen=True)
class DiscoveryRun:
    """The resolved schedule, and for each key whether it was set or follows the weekly run."""

    weekday: str = "Sunday"
    time: str = FOLLOW_TIME
    weekday_set: bool = False
    time_set: bool = False

    @property
    def source(self) -> str:
        """`weekly run` when both keys follow it, else `config`."""
        return FROM_CONFIG if self.weekday_set or self.time_set else FROM_WEEKLY

    @property
    def source_words(self) -> str:
        """How the install and dry run lines name the source."""
        return "follows the weekly run" if self.source == FROM_WEEKLY else "set in config.toml"

    @property
    def weekday_number(self) -> int:
        return WEEKDAYS.index(self.weekday)

    @property
    def hour(self) -> int:
        return int(self.time.split(":")[0])

    @property
    def minute(self) -> int:
        return int(self.time.split(":")[1])


def _following_day(weekly: WeeklyRun) -> str:
    return WEEKDAYS[(weekly.weekday_number - FOLLOW_DAYS_BEFORE) % 7]


def parse_discovery_run(raw: Any, weekly: WeeklyRun, path: Path) -> DiscoveryRun:
    """The table, checked and resolved against the weekly run. `raw` is None when the table is absent.

    Raises:
        DiscoveryRunError: On an unknown key or a malformed value, naming the key.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise DiscoveryRunError(f"{path}: discovery_run must be a table ([discovery_run])")
    unknown = sorted(set(raw) - set(KEYS))
    if unknown:
        raise DiscoveryRunError(f"{path}: unknown key(s) in [discovery_run]: {', '.join(unknown)}; "
                                f"the keys are {', '.join(KEYS)}")
    day = raw.get("weekday", "")
    if not isinstance(day, str):
        raise DiscoveryRunError(f"{path}: discovery_run.weekday {day!r} unknown; one of {', '.join(WEEKDAYS)}, "
                                f"or empty to follow the weekly run")
    weekday = _following_day(weekly)
    if day.strip():
        match = [d for d in WEEKDAYS if d.lower() == day.strip().lower()]
        if not match:
            raise DiscoveryRunError(f"{path}: discovery_run.weekday {day!r} unknown; one of {', '.join(WEEKDAYS)}, "
                                    f"or empty to follow the weekly run")
        weekday = match[0]
    time = raw.get("time", "")
    if not isinstance(time, str):
        raise DiscoveryRunError(f"{path}: discovery_run.time {time!r} must be HH:MM, 24-hour (e.g. \"06:00\"), "
                                f"or empty to follow the weekly run")
    at = FOLLOW_TIME
    if time.strip():
        found = _TIME.match(time.strip())
        if found is None:
            raise DiscoveryRunError(f"{path}: discovery_run.time {time!r} must be HH:MM, 24-hour (e.g. \"06:00\"), "
                                    f"or empty to follow the weekly run")
        at = f"{int(found.group(1)):02d}:{found.group(2)}"
    return DiscoveryRun(weekday=weekday, time=at, weekday_set=bool(day.strip()), time_set=bool(time.strip()))


def _minute_of_week(day: int, hour: int, minute: int) -> int:
    return (day * 24 + hour) * 60 + minute


def too_close(weekly: WeeklyRun, discovery: DiscoveryRun) -> Optional[str]:
    """One warning line when the two starts are under CLOSE_HOURS apart going round the week, else None."""
    week = 7 * 24 * 60
    a = _minute_of_week(weekly.weekday_number, weekly.hour, weekly.minute)
    b = _minute_of_week(discovery.weekday_number, discovery.hour, discovery.minute)
    gap = min((a - b) % week, (b - a) % week)
    if gap >= CLOSE_HOURS * 60:
        return None
    default = parse_discovery_run({}, weekly, Path("config.toml"))
    return (f"the discovery run ({discovery.weekday} {discovery.time}) starts {gap // 60} h {gap % 60:02d} min from "
            f"the weekly run ({weekly.weekday} {weekly.time}); the later one waits for the other's locks. "
            f"Leave [discovery_run] empty to follow the weekly run ({default.weekday} {default.time})")
