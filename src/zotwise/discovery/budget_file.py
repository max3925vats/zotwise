"""The OpenAlex daily budget as the last run saw it, kept for `discovery status`.

The budget is known only from OpenAlex's response headers, so it lives in the memory of the process that made the
calls; status makes none. A process that calls OpenAlex saves the last values it saw (limit, remaining, reset and
when) to <data_dir>/discovery/openalex_budget.json when it ends, and at most once a minute while it runs. OpenAlex
resets the budget at midnight UTC, so a reading from before the last midnight UTC says nothing about today.
"""

import atexit
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from ..net.hosts import OPENALEX_WITH_KEY, Budget, host

FILE_NAME = "openalex_budget.json"
SAVE_EVERY_S = 60.0


def budget_path(data_dir: Path) -> Path:
    return data_dir / "discovery" / FILE_NAME


def save(data_dir: Path, budget: Budget, now: Optional[datetime] = None) -> bool:
    """Writes the budget's values when it has any; returns whether it wrote."""
    if budget.remaining is None or not budget.limit:
        return False
    path = budget_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps({"limit": budget.limit, "remaining": budget.remaining, "reset": budget.reset,
                               "at": (now or datetime.now(timezone.utc)).isoformat()}), encoding="utf-8")
    os.replace(tmp, path)
    return True


def read(data_dir: Path) -> Optional[Dict[str, Any]]:
    try:
        got = json.loads(budget_path(data_dir).read_text(encoding="utf-8"))
        datetime.fromisoformat(str(got["at"]))
        float(got["limit"]), float(got["remaining"])
        return dict(got)
    except (OSError, ValueError, KeyError, TypeError):
        return None


class _Saver:
    """Saves at most once a minute while the process runs, and once at its end."""

    def __init__(self, data_dir: Path, budget: Budget) -> None:
        self.data_dir, self.budget = data_dir, budget
        self.last = 0.0
        self.lock = threading.Lock()

    def seen(self, budget: Budget) -> None:
        with self.lock:
            if time.monotonic() - self.last < SAVE_EVERY_S:
                return
            self.last = time.monotonic()
        self.write()

    def write(self) -> None:
        try:
            save(self.data_dir, self.budget)
        except OSError:
            pass        # a reading for status only: never worth failing a run over


def keep_saved(data_dir: Path) -> None:
    """From now on this process saves the OpenAlex budget it sees (the keyed host's)."""
    budget = host(OPENALEX_WITH_KEY).budget
    saver = _Saver(data_dir, budget)
    budget.observer = saver.seen
    atexit.register(saver.write)


def status_line(data_dir: Path, api_key: Optional[str], now: Optional[datetime] = None) -> str:
    """The budget left today, from this process when it has called OpenAlex (a run), else from the reading a run
    saved today (`discovery status`, which calls nothing)."""
    if not api_key:
        return "OpenAlex budget left today: unknown (no openalex_api_key in config.toml; add one)"
    now = now or datetime.now(timezone.utc)
    live = host(OPENALEX_WITH_KEY).budget
    if live.remaining is not None and live.limit:
        return f"OpenAlex budget left today: {live.remaining:,.0f} of {live.limit:,.0f}"
    got = read(data_dir)
    midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if got is None or datetime.fromisoformat(str(got["at"])) < midnight:
        return "OpenAlex budget left today: unknown (no call since the reset at midnight UTC)"
    at = datetime.fromisoformat(str(got["at"])).astimezone()
    return (f"OpenAlex budget left today: {float(got['remaining']):,.0f} of {float(got['limit']):,.0f} "
            f"(as of {at:%H:%M}; resets at midnight UTC)")


__all__ = ["budget_path", "keep_saved", "read", "save", "status_line"]
