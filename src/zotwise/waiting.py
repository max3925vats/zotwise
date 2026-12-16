"""Whether a scheduled run is waiting for usage, or still holds its lock: for the screens, which must never call
such a run idle or stopped.

A scheduled run that waits for the 5-hour usage window lets go of its locks while it waits, so a run started by
hand is not blocked; the locks alone would then show nothing running for hours. Each run writes one line when it
starts a wait, `wait <seconds> s: <why>` (the weekly run's consolidate step puts `consolidate: ` before it; a
zotwise run log puts its time and logger name before it), and nothing else until the wait ends, but the line
about letting go of the locks written at the same moment. So a run is waiting while its log's last waiting line
has only lines of that moment after it, and its seconds have not run out (with a margin: the next line comes
when the run takes up again). A run killed during its wait reads as waiting until that time, never longer. After
the wait the run takes its locks back, waiting for them when another run took them meanwhile; while it does, its
`<lock>.wanted` file names it, so it is still running.

Nothing here writes, locks or reaches the network.
"""

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .console import RUNS_DIR
from .lock import DISCOVERY, LIBRARY, held_by, lock_path, wanted_by

__all__ = ["WEEKLY_START", "discovery_run_live", "holds_lock", "log_wait", "waiting_runs", "wants_lock"]

WEEKLY_START = " start: weekly run"
# `2026-12-11 10:45:34 wait 1586 s: ...`, `... consolidate: wait 3600 s: ...` (the scripts' logs) or
# `2026-12-11 10:45:34,823 INFO zotwise.run: wait 1586 s: ...` (a zotwise run log).
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_WAIT = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? (?:\w+ [\w.]+: )?(?:consolidate: )?"
                   r"wait (\d+) s: (.*)$")
# scripts/weekly_run.sh waiting for the library lock at its start, one line a poll:
# `2026-12-11 10:45:34 wait: the library lock is held (pid 42 ingest); waited 25 of 120 minutes`. It holds no lock
# while it waits, so without this line the screens would call it idle.
_LOCK_WAIT = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) wait: (the \S+ lock is held .*); waited (\d+) of (\d+) "
                        r"minutes$")
# scripts/auto_backlog.sh also waits in auto_run.log, to keep the weekly run's usage window free: not a wait for
# usage, and that script holds no reading to wait on.
NOT_USAGE = "the weekly run's usage window"
SAME_MOMENT_S = 60      # lines this close after the waiting line belong to the wait's start
MARGIN_S = 600          # after the wait's own time, the run needs a moment to write its next line
TAIL = 200
# A weekly run killed without its end line (a crash, a reboot) leaves its block open in the log. No weekly run lasts
# two days, waits included, so an older open block is a dead run's and claims no later auto run wait.
WEEKLY_OPEN_MAX_S = 48 * 3600


def _tail(path: Path, n: int = TAIL) -> List[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


def _when(stamp: str) -> Optional[float]:
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()     # the logs write local time
    except ValueError:
        return None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes")


def _wait_line(line: str) -> Optional[Dict[str, Any]]:
    """A waiting line: its stamp, the seconds left from it, its message and its kind (usage or lock); else None."""
    match = _WAIT.match(line)
    if match is not None:
        return {"stamp": match.group(1), "seconds": int(match.group(2)), "message": match.group(3), "kind": "usage"}
    match = _LOCK_WAIT.match(line)
    if match is not None:
        left = max(int(match.group(4)) - int(match.group(3)), 0) * 60
        return {"stamp": match.group(1), "seconds": left, "message": match.group(2), "kind": "lock"}
    return None


def log_wait(lines: Sequence[str], now: float) -> Optional[Dict[str, Any]]:
    """The wait the log's lines end on: {"since", "until", "message", "kind"} (kind: usage, or lock for the weekly
    script's own lock wait), or None when they do not end on one."""
    for i in range(len(lines) - 1, -1, -1):
        found = _wait_line(lines[i])
        if found is None:
            continue
        since = _when(found["stamp"])
        if since is None:
            return None
        for later in lines[i + 1:]:
            stamp = _STAMP.match(later)
            at = _when(stamp.group(1)) if stamp else None
            if at is not None and at > since + SAME_MOMENT_S:
                return None          # the run went on after its wait
        if found["message"].startswith(NOT_USAGE):
            return None
        until = since + found["seconds"]
        if now > until + MARGIN_S:
            return None              # the wait's time ran out with nothing after it: the run was stopped
        return {"since": _iso(since), "until": _iso(until), "message": found["message"].strip(),
                "kind": found["kind"]}
    return None


def holds_lock(data_dir: Path, holder: str) -> bool:
    """A live process holds the library or the discovery lock under this holder name (`discovery run <id>`)."""
    for domain in (LIBRARY, DISCOVERY):
        found = held_by(lock_path(data_dir, domain))
        if found is not None and found.endswith(f" {holder}"):
            return True
    return False


def wants_lock(data_dir: Path, holder: str) -> bool:
    """A live process waits for the library or the discovery lock under this holder name (its `<lock>.wanted`
    file): after its usage wait a run takes its locks back, waiting for them when another run took them, and its
    log's last line is then a lock wait's, not a usage wait's."""
    for domain in (LIBRARY, DISCOVERY):
        found = wanted_by(data_dir, domain)
        if found is not None and found.endswith(f" {holder}"):
            return True
    return False


def discovery_run_live(data_dir: Path, run_id: str, now: float) -> bool:
    """The discovery run holds its lock, waits to take it back, or waits for usage holding none (its run log ends
    on a wait): its triage is "not finished" only then, and "stopped" after."""
    log = data_dir / RUNS_DIR / f"{run_id}.log"
    holder = f"discovery run {run_id}"
    return holds_lock(data_dir, holder) or wants_lock(data_dir, holder) or log_wait(_tail(log), now) is not None


def _weekly_block_start(lines: Sequence[str], now: float) -> Optional[float]:
    """The start of the weekly log's last block when it has no end line yet and is young enough to be a live run,
    else None."""
    starts = [i for i, line in enumerate(lines) if WEEKLY_START in line]
    if not starts:
        return None
    block = lines[starts[-1]:]
    if any(" end: " in line for line in block):
        return None
    stamp = _STAMP.match(block[0])
    since = _when(stamp.group(1)) if stamp else None
    if since is None or now - since > WEEKLY_OPEN_MAX_S:
        return None
    return since


def waiting_runs(data_dir: Path, discovery_log: Optional[Path], now: float) -> List[Dict[str, Any]]:
    """Every run waiting for usage now: the weekly run (its consolidate step in weekly_run.log, its ingest,
    summaries and equations steps in auto_run.log), an auto run started on its own, and the discovery run (its
    run log), or the weekly script waiting for the library lock at its start. Each {"run", "since", "until",
    "message", "kind", "log"}."""
    out: List[Dict[str, Any]] = []
    weekly_log, auto_log = data_dir / "weekly_run.log", data_dir / "auto_run.log"
    weekly_lines = _tail(weekly_log)
    open_since = _weekly_block_start(weekly_lines, now)
    wait = log_wait(weekly_lines, now) if open_since is not None else None
    if wait is not None:
        out.append({"run": "weekly run", **wait, "log": str(weekly_log)})
    auto = log_wait(_tail(auto_log), now)
    if auto is not None and wait is None:
        # The weekly run's model steps run through the auto run, which logs to its own file.
        started = datetime.fromisoformat(auto["since"]).timestamp()
        mine = open_since is not None and started >= open_since - SAME_MOMENT_S
        out.append({"run": "weekly run" if mine else "auto run", **auto, "log": str(auto_log)})
    if discovery_log is not None:
        found = log_wait(_tail(discovery_log), now)
        if found is not None:
            out.append({"run": "discovery run", **found, "log": str(discovery_log)})
    return out
