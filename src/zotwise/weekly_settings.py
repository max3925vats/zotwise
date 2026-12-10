"""Parse the `[weekly_run]` table of config.toml: the weekly run's day and time.

Read by `load_config` and by scripts/weekly_report.py, which turns it into the launchd schedule. Every key has a
default, so a config.toml without the table still works. The usage caps moved to `[usage]`
(`usage_caps.py`): `five_hour_max` and `weekly_max` here are still read, as the `[usage]` defaults with a
warning, and are None when absent.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

__all__ = ["WEEKDAYS", "WeeklyRun", "WeeklyRunError", "parse_weekly_run"]

# launchd's StartCalendarInterval numbers weekdays from 0, Sunday.
WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
KEYS = ("weekday", "time", "five_hour_max", "weekly_max", "max_papers")


class WeeklyRunError(ValueError):
    """A `[weekly_run]` value is malformed or unknown."""


@dataclass(frozen=True)
class WeeklyRun:
    # Tuesday 18:30: just after the weekly usage window resets at about 18:00 Eastern.
    weekday: str = "Tuesday"
    time: str = "18:30"
    # Formerly the weekly run's caps; now only stand-ins for the [usage] defaults (None: not set).
    five_hour_max: Optional[float] = None
    weekly_max: Optional[float] = None
    max_papers: int = 40

    @property
    def weekday_number(self) -> int:
        return WEEKDAYS.index(self.weekday)

    @property
    def hour(self) -> int:
        return int(self.time.split(":")[0])

    @property
    def minute(self) -> int:
        return int(self.time.split(":")[1])


def _percent(raw: Dict[str, Any], key: str) -> Optional[float]:
    if key not in raw:
        return None
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise WeeklyRunError(f"weekly_run.{key} must be a percent from 0 to 100")
    return float(value)


def parse_weekly_run(raw: Any, path: Path) -> WeeklyRun:
    """The table, checked, with the defaults for missing keys. `raw` is None when the table is absent.

    Raises:
        WeeklyRunError: On an unknown key or a malformed value, naming the key.
    """
    if raw is None:
        return WeeklyRun()
    if not isinstance(raw, dict):
        raise WeeklyRunError(f"{path}: weekly_run must be a table ([weekly_run])")
    unknown = sorted(set(raw) - set(KEYS))
    if unknown:
        raise WeeklyRunError(f"{path}: unknown key(s) in [weekly_run]: {', '.join(unknown)}; "
                             f"the keys are {', '.join(KEYS)}")
    day = raw.get("weekday", "Tuesday")
    # Case does not matter in config.toml; stored in the spelling launchd's note and the logs use.
    match = [d for d in WEEKDAYS if isinstance(day, str) and d.lower() == day.strip().lower()]
    if not match:
        raise WeeklyRunError(f"{path}: weekly_run.weekday {day!r} unknown; one of {', '.join(WEEKDAYS)}")
    time = raw.get("time", "18:30")
    found = _TIME.match(time.strip()) if isinstance(time, str) else None
    if found is None:
        raise WeeklyRunError(f"{path}: weekly_run.time {time!r} must be HH:MM, 24-hour (e.g. \"18:30\")")
    papers = raw.get("max_papers", 40)
    if isinstance(papers, bool) or not isinstance(papers, int) or papers < 1:
        raise WeeklyRunError(f"{path}: weekly_run.max_papers must be an integer of at least 1")
    return WeeklyRun(weekday=match[0], time=f"{int(found.group(1)):02d}:{found.group(2)}",
                     five_hour_max=_percent(raw, "five_hour_max"),
                     weekly_max=_percent(raw, "weekly_max"), max_papers=papers)
