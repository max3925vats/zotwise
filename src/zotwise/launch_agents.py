"""The launchd agents (the weekly run, the discovery run and the nightly collect): where their plists are, and the day and time an
installed one actually starts at.

launchd never rereads config.toml: an agent keeps the time it was installed with until it is installed again. So
doctor and the control status read the installed time from the plist itself and compare it with the config.
"""

import plistlib
from pathlib import Path
from typing import Any, Dict, Optional

from .config import Config
from .weekly_settings import WEEKDAYS

__all__ = ["AGENTS", "STOP_GRACE_SECONDS", "NIGHTLY", "agent_path", "configured_when", "installed_daily", "installed_when",
           "nightly_state"]

# Seconds launchd gives an agent's run between SIGTERM and SIGKILL when it stops the job (its default is 20): the
# run's trap writes its end line at once, then needs time for the note and the notification.
STOP_GRACE_SECONDS = 60

# Status key, launchd label, what people call it, the command that installs it.
AGENTS = (("weekly", "com.zotwise.weekly", "the scheduled ingest", "scripts/weekly_run.sh --install"),
          ("sunday", "com.zotwise.discovery", "the scheduled discovery", "scripts/discovery_run.sh --install"))

# The nightly collect-only run: daily, so kept apart from the two weekly agents above.
NIGHTLY = ("collect", "com.zotwise.collect", "the nightly discovery collect", "scripts/discovery_run.sh --install-nightly")
# Written by the script's --nightly mode after each night: last, code, failures (in a row), result.
NIGHTLY_STATE = "collect_nightly.txt"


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


def installed_daily(plist: Path) -> Optional[str]:
    """`HH:MM` from a daily agent's StartCalendarInterval, or None when missing or unreadable."""
    try:
        data = plistlib.loads(plist.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    interval = data.get("StartCalendarInterval") if isinstance(data, dict) else None
    if not isinstance(interval, dict):
        return None
    hour, minute = interval.get("Hour"), interval.get("Minute", 0)
    if not (type(hour) is int and type(minute) is int and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def nightly_state(data_dir: Path) -> Optional[Dict[str, Any]]:
    """The last night's result as the script recorded it, or None before the first night."""
    try:
        text = (data_dir / "discovery" / NIGHTLY_STATE).read_text(encoding="utf-8")
    except OSError:
        return None
    raw = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def number(key: str) -> int:
        value = raw.get(key, "")
        return int(value) if value.isdigit() else 0
    # partial: the feeds that failed on a night whose other feeds finished (a good night; empty otherwise).
    partial = [f.strip() for f in raw.get("partial", "").split(",") if f.strip()]
    return {"last": raw.get("last") or None, "code": number("code"), "failures": number("failures"),
            "partial": partial, "result": raw.get("result", "")}
