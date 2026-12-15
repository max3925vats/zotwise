"""Usage readings and the run-or-stop decision. They live here, not in scripts/auto_usage.py, so the session
runner can read usage before each start; the script imports them.

The reading is the last `rate_limit_event` in the newest log (*.log by modification time, any depth) under the data
folder that contains one, so summaries and equations session logs count as extraction ones do. A log with no event
(a run log, the ask server's log, a run that started no session) is skipped, never read as 0, since it says
nothing about usage and a 0 would let sessions start over a cap. A
window whose `resetsAt` (Unix seconds) has passed reads 0; only when no log has an event do both windows read 0, and
the message says "no usage reading found". Malformed lines are skipped. Nothing here writes anything.
"""

import json
import math
import os
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
OWN_LOG = "auto_run.log"            # the script's own log is not a session log
RUN_LOGS = Path("logs") / "runs"    # nor is a zotwise run log
# Nor are these: the ask server's daily log, control jobs' output, the scripts' and launchd's logs. None holds a
# reading, and none says production sessions ran, so none may end an experiment's reading either.
OTHER_LOG_DIRS = (RUN_LOGS, Path("logs") / "ask", Path("logs") / "control")
OTHER_LOG_NAMES = (OWN_LOG, "weekly_run.log")
OTHER_LOG_PATTERNS = ("*_launchd.log", "rematch-*.log")
WAIT_MARGIN = 120                   # sleep until resetsAt plus 2 minutes
WEEKLY_TYPES = ("seven_day", "overage")   # a rejected status on one of these stops instead of waiting


def data_dir(config: Optional[Path] = None) -> Path:
    """`data_dir` from config.toml: relative to the repo root, or absolute. AUTO_RUN_CONFIG names another
    config file (the tests' temp one), so a test never reads or writes the real data folder."""
    config = config or Path(os.environ.get("AUTO_RUN_CONFIG") or REPO_ROOT / "config.toml")
    with config.open("rb") as fh:
        raw = tomllib.load(fh)
    path = Path(str(raw.get("data_dir", "data"))).expanduser()
    return path if path.is_absolute() else config.parent / path


def _session_log_name(name: str) -> bool:
    return name.endswith(".log") and name not in OTHER_LOG_NAMES \
        and not any(fnmatch(name, pattern) for pattern in OTHER_LOG_PATTERNS)


def _candidates(root: Path) -> List[Path]:
    """Every session *.log under root (any depth), newest first. The scripts' own logs, zotwise's run logs
    (logs/runs/), the ask server's and the control jobs' logs never hold an event, so they are left out without
    being read."""
    others = [root / d for d in OTHER_LOG_DIRS]
    stamped: List[Tuple[float, Path]] = []
    # os.walk, not rglob: sessions running meanwhile create and delete temp folders and rename logs, and
    # a folder that vanishes mid-walk is skipped here instead of raising.
    for folder, dirs, files in os.walk(root):
        here = Path(folder)
        if any(here == o or o in here.parents for o in others):
            dirs[:] = []
            continue
        for name in files:
            if not _session_log_name(name):
                continue
            p = here / name
            try:
                if p.is_file():
                    stamped.append((p.stat().st_mtime, p))
            except OSError:
                continue        # renamed or removed since the listing (a session's earlier log kept beside it)
    return [p for _, p in sorted(stamped, key=lambda x: x[0], reverse=True)]


def last_event(log: Optional[Path]) -> Optional[Dict[str, Any]]:
    """`rate_limit_info` of the last `rate_limit_event` in the log, or None."""
    if log is None:
        return None
    found = None
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        if "rate_limit_event" not in line:
            continue        # cheap filter: transcripts run to megabytes
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "rate_limit_event" \
                and isinstance(event.get("rate_limit_info"), dict):
            found = event["rate_limit_info"]
    return found


EXPERIMENTS = "experiments"


def newest_reading(root: Path) -> Tuple[Optional[Path], Optional[Dict[str, Any]], Optional[str]]:
    """The log the reading comes from, its last event and its kind ("production" or "experiment"), or
    (None, None, None).

    Logs are read newest first, each once, stopping at the first with an event, so a large logs tree costs one
    stat per file and reads only the eventless logs newer than the reading (an eventless log is skipped, never
    read as 0). An experiment's session log holds a real reading too, but an experiment can run at any time on
    another model, so its reading stands only while it is newer than every production session log here (outside
    experiments/, with a reading or not): once production work has logged since, the experiment says nothing
    current. Logs that are not session logs (the ask server's, run logs, the scripts') never count here. The
    status and every cap check read through this one rule."""
    experiments = root / EXPERIMENTS
    production_seen = False
    for log in _candidates(root):
        is_experiment = experiments in log.parents
        if is_experiment and production_seen:
            continue
        try:
            info = last_event(log)
        except OSError:
            continue        # removed or unreadable since the listing: not a reading
        if not is_experiment:
            production_seen = True
        if info is not None:
            return log, info, "experiment" if is_experiment else "production"
    return None, None, None


def newest_event(root: Path) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """The reading's log and its last event (newest_reading without the kind)."""
    log, info, _ = newest_reading(root)
    return log, info


def newest_log(root: Path) -> Optional[Path]:
    """The log the reading comes from: the newest one with a `rate_limit_event`, or None."""
    return newest_event(root)[0]


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def window(info: Optional[Dict[str, Any]], name: str, now: float) -> Dict[str, Any]:
    """{"pct", "resets"} for one window; 0 percent when absent or when its reset time has passed."""
    raw = ((info or {}).get("unifiedWindows") or {}).get(name)
    raw = raw if isinstance(raw, dict) else {}
    used, resets = _number(raw.get("utilization")), _number(raw.get("resetsAt"))
    if used is None or resets is None or resets <= now:
        return {"pct": 0.0, "resets": 0}
    return {"pct": round(used * 100, 1), "resets": int(resets)}


def reading(root: Path, now: float) -> Dict[str, Any]:
    log, info = newest_event(root)
    status = str((info or {}).get("status") or "none")
    kind = str((info or {}).get("rateLimitType") or "")
    resets = _number((info or {}).get("resetsAt"))
    # A rejection whose own window has since reset is over.
    rejected = status == "rejected" and (resets is None or resets > now)
    return {"log": str(log) if log else "", "found": info is not None, "status": status, "type": kind, "rejected": rejected,
            "rejected_resets": int(resets) if resets else 0,
            "five_hour": window(info, "five_hour", now), "seven_day": window(info, "seven_day", now)}


def local(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z") if ts else "unknown"


def decide(r: Dict[str, Any], five_max: float, weekly_max: float, max_wait_h: float, now: float,
           can_wait: bool = True) -> Dict[str, Any]:
    """Before each batch: stop at the weekly cap, wait (or stop) at the 5-hour cap, else run.

    `can_wait` is False for a caller that never sleeps (`Thresholds.stop_reason`: ask eval, ingest, summaries,
    equations, discovery, experiment). A 5-hour window over its threshold then stops with the window's reset time,
    instead of a message about sleeping or `--max-wait`, which only scripts/auto_run.sh has.
    """
    week, five = r["seven_day"], r["five_hour"]
    weekly_rejected = r["rejected"] and r["type"].startswith(WEEKLY_TYPES)
    if week["pct"] >= weekly_max or weekly_rejected:
        when = local(week["resets"] or r["rejected_resets"])
        why = f"{r['type']} rejected" if weekly_rejected else f"weekly {week['pct']:g}% >= {weekly_max:g}%"
        return {"action": "stop", "reason": "weekly", "wait": 0,
                "message": f"weekly cap reached ({why}); the window resets {when}"}
    if r["rejected"] and r["rejected_resets"]:
        # A rejected 5-hour reading waits for its reset whatever the utilization says, so a batch is never
        # started into a limit that is known to be in force.
        five = {"pct": max(five["pct"], 100.0), "resets": five["resets"] or r["rejected_resets"]}
    if five["pct"] >= five_max:
        if not five["resets"]:
            return {"action": "stop", "reason": "no_reset", "wait": 0,
                    "message": f"5-hour {five['pct']:g}% with no reset time"}
        wait = max(int(math.ceil(five["resets"] + WAIT_MARGIN - now)), 0)
        if not can_wait:
            return {"action": "stop", "reason": "five_hour", "wait": wait,
                    "message": f"5-hour {five['pct']:g}% >= {five_max:g}%; the window resets {local(five['resets'])}"}
        if wait > max_wait_h * 3600:
            return {"action": "stop", "reason": "max_wait", "wait": wait,
                    "message": f"5-hour {five['pct']:g}% >= {five_max:g}%, wait {wait / 3600:.1f} h is over "
                               f"--max-wait {max_wait_h:g} h"}
        return {"action": "wait", "reason": "five_hour", "wait": wait,
                "message": f"5-hour {five['pct']:g}% >= {five_max:g}%, sleeping until "
                           f"{local(five['resets'] + WAIT_MARGIN)}"}
    # With no event in any log both windows read 0; say so, so 0 is never taken for a measured reading.
    found = "" if r.get("found", True) else "no usage reading found; "
    return {"action": "run", "reason": "under_caps", "wait": 0,
            "message": f"{found}5-hour {five['pct']:g}%, weekly {week['pct']:g}%: under the caps"}



# The built-in caps: only the defaults of config's [usage] table (usage_caps.py).
FIVE_HOUR_MAX, WEEKLY_MAX = 90.0, 60.0


@dataclass(frozen=True)
class Thresholds:
    """The 5-hour and weekly percents at or over which no new session starts, the task whose caps they are and
    where each came from, for the stop line."""

    five_hour_max: float = FIVE_HOUR_MAX
    weekly_max: float = WEEKLY_MAX
    task: str = ""
    five_hour_source: str = ""
    weekly_source: str = ""

    @property
    def off(self) -> bool:
        """`--five-hour-max 100 --weekly-max 100`: no check for this run."""
        return self.five_hour_max >= 100 and self.weekly_max >= 100

    def stop_reason(self, root: Path, now: Optional[float] = None, flag: bool = True) -> Optional[str]:
        """None when a new session may start; else the one line saying why not. A reading that would make
        auto_run.sh wait (the 5-hour window over its cap) also stops new starts here, naming the window's reset
        time: a command typed by hand never sleeps, so the message promises no sleep. The line also
        names the task's cap and, with `flag`, the option that passes it for one run (a script that takes no
        cap options says only which cap and where it is set)."""
        at = time.time() if now is None else now
        d = decide(reading(root, at), self.five_hour_max, self.weekly_max, 0, at, can_wait=False)
        if d["action"] == "run":
            return None
        return f"usage threshold: {d['message']}{self._whose(d['reason'], flag)}"

    def _whose(self, reason: str, flag: bool = True) -> str:
        """Which task's cap it was, from where, and the flag for one run past it (empty without a task)."""
        if not self.task:
            return ""
        weekly = reason == "weekly"
        source = self.weekly_source if weekly else self.five_hour_source
        option = "--weekly-max" if weekly else "--five-hour-max"
        where = f", {source}" if source else ""
        past = f"; to go past it for one run, add {option} 100" if flag else ""
        return f" ({self.task} cap{where}){past}"
