"""Whether a scheduled run is waiting for usage, or still holds its lock: for the screens, which must never call
such a run idle or stopped; and whether a weekly run is in progress, for the model work that gives way to one.

A scheduled run that waits for the 5-hour usage window lets go of its locks while it waits, so a run started by
hand is not blocked; the locks alone would then show nothing running for hours. Each run writes one line when it
starts a wait, `wait <seconds> s: <why>` (the weekly run's consolidate step puts `consolidate: ` before it; a
zotwise run log puts its time and logger name before it), and nothing else until the wait ends, but the line
about letting go of the locks written at the same moment. So a run is waiting while its log's last waiting line
has only lines of that moment after it, and its seconds have not run out (with a margin: the next line comes
when the run takes up again). A run stopped during its wait writes its end line (`end: stopped (SIGTERM)` from the
scripts, `interrupted (SIGTERM)` from a zotwise run), which ends the wait however soon it came; a wait that began
before the machine last booted is over, since no process outlives a boot; so is one whose waiting line names its
process (`wait <seconds> s (pid <n>): <why>`) once that process is gone; a run killed otherwise (a line from before
the id was written) reads as waiting until the wait's time, never longer. After the wait the run takes its locks back, waiting for them when another
run took them meanwhile; while it does, its `<lock>.wanted` file names it, so it is still running.

Nothing here writes, locks or reaches the network.
"""

import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import auto_log
from .console import RUNS_DIR
from .lock import (DISCOVERY, LIBRARY, _read_boot_time, alive, boot_time, held_by, lock_path, process_start, reused,
                   waiters)

__all__ = ["WEEKLY_FIX", "WEEKLY_START", "_read_boot_time", "boot_time", "discovery_run_live", "holds_lock", "log_wait",
           "waiting_runs", "wants_lock", "weekly_block", "weekly_in_progress", "weekly_log_tail"]

WEEKLY_START = " start: weekly run"
# `2026-12-11 10:45:34 wait 1586 s: ...`, `... consolidate: wait 3600 s: ...` (the scripts' logs) or
# `2026-12-11 10:45:34,823 INFO zotwise.run: wait 1586 s: ...` (a zotwise run log).
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# The waiting process's id follows the seconds, `wait 1586 s (pid 4242): ...`, so a wait whose process is gone is
# over at once; lines from before the id was written have none.
_WAIT = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? (?:\w+ [\w.]+: )?(?:consolidate: )?"
                   r"wait (\d+) s(?: \(pid (\d+)\))?: (.*)$")
# A script waiting for a lock, one line a poll: scripts/weekly_run.sh at its start,
# `2026-12-11 10:45:34 wait: the library lock is held (pid 42 ingest); waited 25 of 120 minutes`, and
# scripts/auto_run.sh after its usage wait when another run took a lock meanwhile,
# `... wait: a lock is held by another zotwise run, taken while ...; waited 30 of 120 minutes, checking every 5
# minutes`. Neither holds a lock while it waits, so without these lines the screens would call it idle. A lock's name
# may be more than one word: the old single lock is `the old ingest lock`.
_LOCK_WAIT = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) wait: ((?:the .+?|a) lock is held .*?); waited (\d+) of "
                        r"(\d+) minutes(?:, checking every \d+ minutes)?$")
# The line a run writes as it ends: the scripts' `end: ...` (a signal's too), `stop: ...` and `done: ...` lines,
# a zotwise run log's `interrupted (...)` line on a signal and its bare `exit: N` last line. After one the run is
# not waiting, however soon.
_ENDED = re.compile(r"^(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)? (?:\w+ [\w.]+: )?(?:end: |stop: |done: |interrupted \()"
                    r"|exit: \d+$)")
SAME_MOMENT_S = 60      # lines this close after the waiting line belong to the wait's start
MARGIN_S = 600          # after the wait's own time, the run needs a moment to write its next line
TAIL = 200
# A weekly run killed without its end line (a crash, a reboot) leaves its block open in the log. No weekly run lasts
# two days, waits included, so an older open block is a dead run's and claims no later auto run wait.
WEEKLY_OPEN_MAX_S = 48 * 3600
# The weekly script's start line ends with its process id (`...; pid 12345`), so a block with no end line can be told
# a live run's from a dead one's. Lines from before it wrote one have none.
_START_PID = re.compile(r"; pid (\d+)\s*$")
# The weekly script's own end line, `<date> <time> end: <outcome>`; a step line whose text holds " end: " is not one.
_END_LINE = re.compile(r"^\S+ \S+ end: (.*)$")
# What starts the weekly run again after one that stopped without its end line: nothing resumes it on its own.
WEEKLY_FIX = "scripts/weekly_run.sh --now"


def _tail(path: Path, n: int = TAIL) -> List[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


def weekly_log_tail(data_dir: Path) -> List[str]:
    """The weekly run's log, its last 400 lines: more than a weekly run's block ever holds."""
    return _tail(data_dir / "weekly_run.log", 400)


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
        pid = int(match.group(3)) if match.group(3) else None
        return {"stamp": match.group(1), "seconds": int(match.group(2)), "message": match.group(4), "kind": "usage",
                "pid": pid}
    match = _LOCK_WAIT.match(line)
    if match is not None:
        left = max(int(match.group(4)) - int(match.group(3)), 0) * 60
        return {"stamp": match.group(1), "seconds": left, "message": match.group(2), "kind": "lock", "pid": None}
    return None


def log_wait(lines: Sequence[str], now: float) -> Optional[Dict[str, Any]]:
    """The wait the log's lines end on: {"since", "until", "message", "kind"} (kind: usage, or lock for a script's
    own lock wait), or None when they do not end on one."""
    for i in range(len(lines) - 1, -1, -1):
        found = _wait_line(lines[i])
        if found is None:
            continue
        since = _when(found["stamp"])
        if since is None:
            return None
        for later in lines[i + 1:]:
            if _ENDED.match(later):
                return None          # the run ended (stopped by a signal, or at a cap) during or after its wait
            stamp = _STAMP.match(later)
            at = _when(stamp.group(1)) if stamp else None
            if at is not None and at > since + SAME_MOMENT_S:
                return None          # the run went on after its wait
        booted = boot_time()
        if booted is not None and since < booted:
            return None              # a restart since the wait began killed the run
        pid = found["pid"]
        if pid is not None and (not alive(pid) or reused(since, process_start(pid), booted)):
            return None              # the waiting process is gone (killed with no end line), or its id was handed on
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
    """A live process waits for the library or the discovery lock under this holder name (its line in
    `<lock>.wanted`, among any other waiters'): after its usage wait a run takes its locks back, waiting for them
    when another run took them, and its log's last line is then a lock wait's, not a usage wait's."""
    return any(found.endswith(f" {holder}") for domain in (LIBRARY, DISCOVERY) for found in waiters(data_dir, domain))


def discovery_run_live(data_dir: Path, run_id: str, now: float) -> bool:
    """The discovery run holds its lock, waits to take it back, or waits for usage holding none (its run log ends
    on a wait): its triage is "not finished" only then, and "stopped" after."""
    log = data_dir / RUNS_DIR / f"{run_id}.log"
    holder = f"discovery run {run_id}"
    return holds_lock(data_dir, holder) or wants_lock(data_dir, holder) or log_wait(_tail(log), now) is not None


def stopped_by_signal(end: Optional[str]) -> bool:
    """Whether a weekly end line's outcome ("stopped (SIGTERM)", from the script's trap) says a signal stopped
    the run."""
    return (end or "").startswith("stopped (SIG")


def weekly_block(lines: Sequence[str], now: float, is_alive: Callable[[int], bool] = alive,
                 started: Optional[Callable[[int], Optional[float]]] = None) -> Optional[Dict[str, Any]]:
    """The weekly log's last block, as the screens read it: {"state", "since", "pid", "last_line_at", "end"}, or
    None when the log has no block. end is the end line's outcome, None without one.

    state is "ended" when the block has its end line (a run stopped by a signal writes one too); with none,
    "running" while the process its start line names lives, whatever the block's age, and "stopped" once it is
    gone (killed from outside: a restart, a logout). A block that started before the machine last booted is
    "stopped" though its process id may be alive: the restart killed the run, and a new process holds the id; so is
    one whose id names a process that started after the block did (the run was killed hard, and the id handed on).
    A block whose start line names no process (written before the script recorded it) and that started after the
    boot is "unknown" while it is younger than two days and "stopped" after. `is_alive` and `started` are the
    process probes (a test's or doctor's)."""
    starts = [i for i, line in enumerate(lines) if WEEKLY_START in line]
    if not starts:
        return None
    block = lines[starts[-1]:]
    stamp = _STAMP.match(block[0])
    since = _when(stamp.group(1)) if stamp else None
    pid_match = _START_PID.search(block[0])
    pid = int(pid_match.group(1)) if pid_match else None
    last = next((m.group(1) for m in (_STAMP.match(line) for line in reversed(block)) if m), None)
    out: Dict[str, Any] = {"since": since, "pid": pid, "last_line_at": last, "end": None}
    ends = [m.group(1).strip() for m in (_END_LINE.match(line) for line in block) if m]
    if ends:
        return {**out, "state": "ended", "end": ends[-1]}
    booted = boot_time()
    if since is not None and booted is not None and since < booted:
        return {**out, "state": "stopped"}
    if pid is None:
        young = since is not None and now - since <= WEEKLY_OPEN_MAX_S
        return {**out, "state": "unknown" if young else "stopped"}
    live = is_alive(pid) and not reused(since, (started or process_start)(pid), booted)
    return {**out, "state": "running" if live else "stopped"}


@dataclass(frozen=True)
class WeeklyRun:
    """A weekly run in progress: when it started and its process id, each None when its start line has none."""

    since: Optional[float]
    pid: Optional[int]

    @property
    def words(self) -> str:
        """`a weekly run is in progress (started 2026-12-22 18:30, pid 4242)`."""
        parts = [f"started {datetime.fromtimestamp(self.since):%Y-%m-%d %H:%M}"] if self.since is not None else []
        parts += [f"pid {self.pid}"] if self.pid is not None else []
        return "a weekly run is in progress" + (f" ({', '.join(parts)})" if parts else "")


def _in_progress(lines: Sequence[str], now: float) -> Optional[WeeklyRun]:
    found = weekly_block(lines, now)
    if found is None or found["state"] not in ("running", "unknown"):
        return None
    return WeeklyRun(found["since"], found["pid"])


def weekly_in_progress(data_dir: Path, now: Optional[float] = None) -> Optional[WeeklyRun]:
    """The weekly run in progress, or None: what triage, the ask eval and the bench ask before they start model
    work. It is the weekly log's last block, as the screens read it (`weekly_block`), and no clock: a run started
    by hand or late counts, one waiting for usage with no lock held counts, and one that ended, was stopped or was
    killed does not, whatever the schedule says. No log, or one that cannot be read, is no run."""
    return _in_progress(weekly_log_tail(data_dir), time.time() if now is None else now)


def waiting_runs(data_dir: Path, discovery_log: Optional[Path], now: float) -> List[Dict[str, Any]]:
    """Every run waiting for usage now: the weekly run (its consolidate step in weekly_run.log, its ingest,
    summaries and equations steps in auto_run.log), an auto run started on its own, and the discovery run (its
    run log), or the weekly script waiting for the library lock at its start. Each {"run", "since", "until",
    "message", "kind", "log"}. A backlog, backfill or trial-arm run giving way to a weekly run is listed too, with
    the kind `weekly_run` and no `until`: it is no wait for usage, but it holds no lock either."""
    out: List[Dict[str, Any]] = []
    weekly_log, auto_path = data_dir / "weekly_run.log", data_dir / "auto_run.log"
    # The same tail the status reads the block from: a long lock wait at the start must not push the start line out.
    weekly_lines = weekly_log_tail(data_dir)
    weekly = _in_progress(weekly_lines, now)
    open_since = weekly.since if weekly is not None else None
    wait = log_wait(weekly_lines, now) if open_since is not None else None
    if wait is not None:
        out.append({"run": "weekly run", **wait, "log": str(weekly_log)})
    auto_lines = _tail(auto_path, 400)
    # A backlog run's lines carry its process id: read apart, so they never end the weekly run's wait.
    auto = log_wait(auto_log.untagged(auto_lines), now)
    if auto is not None and wait is None:
        # The weekly run's model steps run through the auto run, which logs to its own file.
        started = datetime.fromisoformat(auto["since"]).timestamp()
        mine = open_since is not None and started >= open_since - SAME_MOMENT_S
        out.append({"run": "weekly run" if mine else "auto run", **auto, "log": str(auto_path)})
    for block in {b.pid: b for b in auto_log.blocks(auto_lines) if b.pid is not None}.values():
        hold = block.hold
        if hold is not None:
            since = _when(block.lines[-1][:19])
            out.append({"run": "auto run", "since": _iso(since) if since is not None else None, "until": None,
                        "message": hold, "kind": "weekly_run", "log": str(auto_path)})
            continue
        own = log_wait(block.lines, now)
        if own is not None:
            out.append({"run": "auto run", **own, "log": str(auto_path)})
    if discovery_log is not None:
        found = log_wait(_tail(discovery_log), now)
        if found is not None:
            out.append({"run": "discovery run", **found, "log": str(discovery_log)})
    return out
