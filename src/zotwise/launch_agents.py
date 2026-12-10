"""The two launchd agents (the weekly run and the discovery run): where their plists are, and the day and time an
installed one actually starts at.

launchd never rereads config.toml: an agent keeps the time it was installed with until it is installed again. So
doctor and the control status read the installed time from the plist itself and compare it with the config.
"""

import plistlib
from pathlib import Path
from typing import Optional

from .config import Config
from .weekly_settings import WEEKDAYS

__all__ = ["AGENTS", "agent_path", "configured_when", "installed_when"]

# Status key, launchd label, what people call it, the command that installs it.
AGENTS = (("weekly", "com.zotwise.weekly", "the weekly run", "scripts/weekly_run.sh --install"),
          ("sunday", "com.zotwise.discovery", "the discovery run", "scripts/discovery_run.sh --install"))


def agent_path(home: Path, label: str) -> Path:
    return home / "Library" / "LaunchAgents" / f"{label}.plist"


def installed_when(plist: Path) -> Optional[str]:
    """`<Weekday> HH:MM` from the plist's StartCalendarInterval (launchd counts weekdays from Sunday = 0), or None
    when the file is missing, unreadable or has no single weekly start."""
    try:
        data = plistlib.loads(plist.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    interval = data.get("StartCalendarInterval") if isinstance(data, dict) else None
    if not isinstance(interval, dict):
        return None
    day, hour, minute = interval.get("Weekday"), interval.get("Hour"), interval.get("Minute", 0)
    if not (isinstance(day, int) and isinstance(hour, int) and isinstance(minute, int)):
        return None
    if any(isinstance(v, bool) for v in (day, hour, minute)):
        return None
    if not (0 <= day <= 7 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    # launchd also takes 7 for Sunday.
    return f"{WEEKDAYS[day % 7]} {hour:02d}:{minute:02d}"


def configured_when(cfg: Config, key: str) -> str:
    """`<Weekday> HH:MM` the config gives the agent of status key `key`."""
    run = cfg.weekly_run if key == "weekly" else cfg.discovery_run
    return f"{run.weekday} {run.time}"
