"""The two writer locks, so that no two processes write the same stores, caches or vault folders at once.

`<data_dir>/library.lock` covers the library's stores and files: state, corpus, checks, summaries, equations, merges,
`out/`, the run log and the vault's paper and hub folders. `<data_dir>/discovery.lock` covers `discovery.sqlite` and
the Discovery folder. A command takes the locks its writes need through `locks`, always library first, then
discovery, so two commands can never wait on each other in a cycle. Dry runs and status commands take none.

Each file records the holder's process id. A lock whose process is gone is stale: it is removed and the caller is
told. On exit, a run removes a lock only while the file is still its own.

Transition: `<data_dir>/ingest.lock` was the one lock before the two locks. While it exists and its process is
alive (a run started under the old single lock), every command refuses as though both locks were held. A stale
one is removed as before.

Every take and release appends one line to `<data_dir>/logs/lock_history/<YYYY-MM>.jsonl`, the month of the event
(UTC). The protected-path check (`ingest/protected.py`) reads it to tell a change under a lock another live process
held from a session's own. Each take deletes month files older than the previous month: a closed month
races with nothing, where rewriting a file others append to would.
"""

import calendar
import ctypes
import ctypes.util
import functools
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .exit_codes import EXIT_LOCK

LIBRARY, DISCOVERY = "library", "discovery"
ORDER = (LIBRARY, DISCOVERY)                 # the one order locks are taken in
BOTH = ORDER
LIBRARY_LOCK, DISCOVERY_LOCK = "library.lock", "discovery.lock"
LOCK_FILES = {LIBRARY: LIBRARY_LOCK, DISCOVERY: DISCOVERY_LOCK}
LEGACY_LOCK = "ingest.lock"                  # the old single lock; refused while its process lives
HISTORY_DIR = Path("logs") / "lock_history"     # one <YYYY-MM>.jsonl per month
LEGACY_HISTORY = Path("logs") / "lock_history.jsonl"     # the old single file, moved at first use
NEAR_MONTH_START = 7 * 86400     # within this of a month's start, the previous month is read too
WANTED = ".wanted"                           # `<lock>.wanted`: processes waiting for that lock, one line each
# An empty lock file is a process stopped between creating the lock and writing its id. A live run writes its id at
# once, so one this old is no longer being written and is treated as stale.
EMPTY_STALE_SECONDS = 60
_PID = re.compile(r"^pid (\d+) ")


class LockHeld(Exception):
    """Another zotwise run holds a lock this command needs."""


class Interrupted(BaseException):
    """A termination signal arrived. A BaseException like KeyboardInterrupt, so every `finally`
    runs and no `except Exception` swallows it."""

    def __init__(self, signum: int, detail: str = "") -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum
        # What the stop leaves that the stop line should name (a batch already submitted and recorded).
        self.detail = detail


def lock_path(data_dir: Path, domain: str) -> Path:
    """`<data_dir>/library.lock` or `<data_dir>/discovery.lock`."""
    return data_dir / LOCK_FILES[domain]


def _alive(pid: int) -> bool:
    # 0 and below name a process group, not a process (kill(0, 0) reaches this process's own group), and a number
    # past the C int range is no pid at all: neither is a live process.
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError, ValueError):
        return False
    except PermissionError:
        return True      # a process another user owns is still a process
    return True


def alive(pid: int) -> bool:
    """A process with this id lives (one another user owns included)."""
    return _alive(pid)


@functools.lru_cache(maxsize=1)
def _read_boot_time() -> Optional[float]:
    # The kernel's own record, read without starting a process. Not time.time() minus a monotonic clock: on macOS
    # CLOCK_MONOTONIC stops while the Mac sleeps, which would put the boot later than it was (by every sleep since)
    # and read a live run that started before a sleep as killed. macOS keeps the boot time in the sysctl
    # kern.boottime (a struct timeval); Linux in /proc/stat's btime line. Elsewhere, or when the read fails, there
    # is none and the pid alone decides.
    try:
        if sys.platform == "darwin":
            libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            buf = (ctypes.c_long * 2)()            # tv_sec, then tv_usec and padding
            size = ctypes.c_size_t(ctypes.sizeof(buf))
            if libc.sysctlbyname(b"kern.boottime", buf, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
                return None
            return float(buf[0]) if buf[0] > 0 else None
        if sys.platform.startswith("linux"):
            for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return None


def boot_time() -> Optional[float]:
    """When this machine last booted (seconds since the epoch), or None when it cannot be read."""
    return _read_boot_time()


# sysctl names for one process's kinfo_proc: CTL_KERN, KERN_PROC, KERN_PROC_PID.
_KERN_PROC_PID = (1, 14, 1)
_KINFO_PROC_SIZE = 648


def process_start(pid: int) -> Optional[float]:
    """When the process with this id started (seconds since the epoch), or None when there is none or it cannot be
    read. Read from the kernel, never by running ps: on macOS the sysctl kern.proc.pid's kinfo_proc, whose first
    field is the start time (a struct timeval); on Linux /proc/<pid>/stat's start, in clock ticks after the boot."""
    if pid <= 0:
        return None
    try:
        if sys.platform == "darwin":
            libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            mib = (ctypes.c_int * 4)(*_KERN_PROC_PID, pid)
            buf = ctypes.create_string_buffer(_KINFO_PROC_SIZE * 2)
            size = ctypes.c_size_t(len(buf))
            if libc.sysctl(mib, 4, buf, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0 or size.value == 0:
                return None              # no such process: the kernel answers with nothing
            sec = ctypes.c_long.from_buffer_copy(buf.raw, 0).value
            usec = ctypes.c_int.from_buffer_copy(buf.raw, ctypes.sizeof(ctypes.c_long)).value
            return sec + usec / 1e6 if sec > 0 else None
        if sys.platform.startswith("linux"):
            booted = boot_time()
            text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
            # The command name, in parentheses, may hold spaces: the fields start after its last `)`.
            ticks = int(text.rsplit(")", 1)[1].split()[19])
            return None if booted is None else booted + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, AttributeError, TypeError, OverflowError):
        return None
    return None


# A process writes its record (a lock, a `.wanted` line, a log line naming it) after it started. One that started
# later than this after the record is another process that was handed the same id. The margin covers a clock
# set back between a start and its record; ids come round again only after many thousands of processes.
START_MARGIN_SECONDS = 60


def reused(written: Optional[float], started: Optional[float], booted: Optional[float]) -> bool:
    """Whether a record written at `written` (seconds since the epoch) naming a live process id cannot be that
    process's: written before the machine last booted (no process outlives a boot), or the process now holding the
    id started after it. Unknown times prove nothing, so the id is then taken at its word."""
    if written is None:
        return False
    if booted is not None and written < booted:
        return True
    return started is not None and started > written + START_MARGIN_SECONDS


def writer_alive(pid: int, written: Optional[float]) -> bool:
    """The process that wrote a record naming `pid` at `written` still lives: the id is alive and was not handed
    on since (`reused`)."""
    return _alive(pid) and not reused(written, process_start(pid), boot_time())


def _mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(errors="replace")
    except FileNotFoundError:
        return None


def _old_empty(path: Path, text: Optional[str]) -> bool:
    """An empty lock file older than EMPTY_STALE_SECONDS: no run is still about to write its id into it."""
    if text is None or text.strip():
        return False
    try:
        return time.time() - path.stat().st_mtime > EMPTY_STALE_SECONDS
    except FileNotFoundError:
        return False


def _stale(path: Path, text: str) -> bool:
    """A lock whose recorded process is gone, or an old empty one."""
    if _old_empty(path, text):
        return True
    match = _PID.match(text)
    return match is not None and not writer_alive(int(match.group(1)), _mtime(path))


def _clear_stale(path: Path, text: str, notify: Callable[[str], None]) -> bool:
    """Remove a stale lock (`_stale`). True when removed. The file is renamed aside first and checked again, so a run
    that took the lock in between is never removed by mistake: its file has its own id, or, while still empty, is
    too new to be stale (renaming keeps the modification time)."""
    if not _stale(path, text):
        return False
    aside = path.with_name(f".{path.name}.stale.{os.getpid()}")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return True      # another run cleared it first
    again = _read(aside)
    if again != text or (not text.strip() and not _old_empty(aside, again)):
        os.rename(aside, path)   # not the file we judged stale: put it back
        return False
    aside.unlink()
    why = ("an empty lock file, left by a process stopped before it wrote its id" if not text.strip()
           else f"{text.strip()}: that process is no longer running")
    notify(f"removed a stale lock {path} ({why})")
    return True


def held_by(path: Path) -> Optional[str]:
    """Who holds the lock, without taking it: the file's text when its process is alive or cannot be read from it,
    None when free, stale (an old empty file included, or one whose id now names another process: written before
    the last boot, or before that process started) or this process's own. A stale lock is left for the next run
    that takes the lock to clear."""
    text = _read(path)
    if text is None or _old_empty(path, text):
        return None
    match = _PID.match(text)
    if match is not None and (int(match.group(1)) == os.getpid()
                              or not writer_alive(int(match.group(1)), _mtime(path))):
        return None
    return text.strip() or "an empty lock file"


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


def _name(path: Path) -> str:
    """`the library lock` for library.lock, else the file name."""
    for domain, file in LOCK_FILES.items():
        if path.name == file:
            return f"the {domain} lock"
    return path.name


@contextmanager
def lock(path: Path, holder: str, notify: Callable[[str], None] = _stderr) -> Iterator[None]:
    """One lock file. O_EXCL makes taking it atomic. `holder` names this run in the file; `notify` hears about a
    stale lock removed on the way in."""
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            text = _read(path)
            if text is not None and _clear_stale(path, text, notify):
                continue
            shown = "released while checking; run again" if text is None else text.strip() or "an empty lock file"
            raise LockHeld(f"another zotwise run holds {_name(path)} {path} ({shown})") from None
    else:
        raise LockHeld(f"could not take {path}: it keeps reappearing; run again")
    mine = f"pid {os.getpid()} {holder}\n"
    created = os.fstat(fd).st_ino
    open_fd: Optional[int] = fd
    try:
        os.write(fd, mine.encode())
        os.close(fd)
        open_fd = None
        yield
    finally:
        if open_fd is not None:
            os.close(open_fd)
        # Only the owner removes the lock: the file with its id, or the very file it created when writing the id
        # failed partway (empty or cut short), which would otherwise block every writer until it went stale.
        text = _read(path)
        if text == mine or (text is not None and mine.startswith(text) and _inode(path) == created):
            path.unlink(missing_ok=True)


def _inode(path: Path) -> Optional[int]:
    try:
        return path.stat().st_ino
    except FileNotFoundError:
        return None


def check_legacy(data_dir: Path, notify: Callable[[str], None] = _stderr) -> None:
    """The transition rule: a live `ingest.lock` holder counts as holding both locks; a stale one is removed.

    Raises:
        LockHeld: The old lock's process is alive.
    """
    path = data_dir / LEGACY_LOCK
    text = _read(path)
    if text is None or _clear_stale(path, text, notify):
        return
    raise LockHeld(f"another zotwise run holds {path} ({text.strip() or 'an empty lock file'}), the lock of a run "
                   f"started before the two locks: it counts as holding both the library and the discovery lock")


def legacy_holder(data_dir: Path) -> Optional[str]:
    """`held_by` for the pre-59 lock: its holder while alive, without clearing anything."""
    return held_by(data_dir / LEGACY_LOCK)


# ---- lock history -------------------------------------------------------------------------------------------------

def _month(t: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(t))


def _previous_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:])
    return f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}"


def history_path(data_dir: Path, t: Optional[float] = None) -> Path:
    """The month file an event at `t` (default now) goes to."""
    return data_dir / HISTORY_DIR / f"{_month(time.time() if t is None else t)}.jsonl"


def _append_history(data_dir: Path, domain: str, holder: str, event: str) -> None:
    """One line per take and release. A failure to write it never stops a run: the history only softens the
    protected check, so a missing line can at worst fail a session that a line would have excused."""
    now = time.time()
    line = {"t": round(now, 3), "pid": os.getpid(), "holder": holder, "lock": domain, "event": event}
    try:
        if event == "take":
            _tidy_history(data_dir, now)
        path = history_path(data_dir, now)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, sort_keys=True) + "\n")
    except OSError:
        pass


def _tidy_history(data_dir: Path, now: float) -> None:
    """At a take: the old single file moves into the month files once, and months older than the previous one go."""
    _move_legacy(data_dir)
    keep_from = _previous_month(_month(now))
    folder = data_dir / HISTORY_DIR
    for path in folder.glob("*.jsonl") if folder.is_dir() else ():
        if re.fullmatch(r"\d{4}-\d{2}", path.stem) and path.stem < keep_from:
            path.unlink(missing_ok=True)


def _move_legacy(data_dir: Path) -> None:
    """`logs/lock_history.jsonl` into its month files. It is first renamed aside, so of two processes doing this at
    once only the one whose rename succeeds moves the lines."""
    legacy = data_dir / LEGACY_HISTORY
    if not legacy.exists():
        return
    aside = legacy.with_name(f"{legacy.name}.moving.{os.getpid()}")
    try:
        os.rename(legacy, aside)
    except FileNotFoundError:
        return      # another process moved it first
    by_month: Dict[str, List[str]] = {}
    for raw in aside.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            month = _month(float(json.loads(raw)["t"]))
        except (ValueError, KeyError, TypeError):
            continue      # a torn line
        by_month.setdefault(month, []).append(raw)
    for month, lines in sorted(by_month.items()):
        path = data_dir / HISTORY_DIR / f"{month}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Appended, never rewritten: other processes may be appending to this month already. Holds pair a take with
        # its release by process and lock, so the moved lines need not come first.
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    aside.unlink()


def _history_text(data_dir: Path, now: float) -> str:
    """The current month's lines and, near the start of a month, the previous month's first. Before the move, the
    old single file's too."""
    month = _month(now)
    months = [month]
    if now - calendar.timegm(time.strptime(month + "-01", "%Y-%m-%d")) < NEAR_MONTH_START:
        months.insert(0, _previous_month(month))
    paths = [data_dir / LEGACY_HISTORY] + [data_dir / HISTORY_DIR / f"{m}.jsonl" for m in months]
    parts = []
    for path in paths:
        try:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            continue
    return "\n".join(parts)


@dataclass(frozen=True)
class Hold:
    """One stretch of time a process held a lock, from the history. `end` None: not released (still held, or the
    process died holding it)."""

    pid: int
    holder: str
    lock: str
    start: float
    end: Optional[float]


def holds(data_dir: Path, now: Optional[float] = None) -> List[Hold]:
    """Every hold the history records (the months `_history_text` reads), takes paired with their releases by process
    and lock."""
    text = _history_text(data_dir, time.time() if now is None else now)
    open_: Dict[Tuple[int, str], Tuple[str, float]] = {}
    out: List[Hold] = []
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
            pid, domain, t, event = int(row["pid"]), str(row["lock"]), float(row["t"]), row["event"]
        except (ValueError, KeyError, TypeError):
            continue      # a torn last line from a concurrent append
        if event == "take":
            open_[(pid, domain)] = (str(row.get("holder", "")), t)
        elif event == "release" and (pid, domain) in open_:
            holder, start = open_.pop((pid, domain))
            out.append(Hold(pid, holder, domain, start, t))
    out.extend(Hold(pid, holder, domain, start, None) for (pid, domain), (holder, start) in open_.items())
    return out


def _still_holds(data_dir: Path, h: Hold) -> bool:
    """An unreleased hold is current only while its process lives and the lock file still names it: a process that died
    holding it, whose pid was later reused, does not count."""
    text = _read(lock_path(data_dir, h.lock)) if h.lock in LOCK_FILES else None
    return bool(text and text.startswith(f"pid {h.pid} ") and _alive(h.pid))


def held_during(data_dir: Path, domain: str, start: float, end: float, pid: Optional[int] = None) -> Optional[str]:
    """`pid <n> <holder>` of a process other than `pid` (default: this one) that held the domain's lock at any time
    between `start` and `end` (time.time() seconds), or None. An unreleased hold counts while its process lives."""
    me = os.getpid() if pid is None else pid
    for h in holds(data_dir):
        if h.lock != domain or h.pid == me:
            continue
        stop = h.end if h.end is not None else (end if _still_holds(data_dir, h) else h.start)
        if h.start <= end and stop >= start:
            return f"pid {h.pid} {h.holder}"
    return None


# ---- taking the locks a command needs -----------------------------------------------------------------------------

LOCK_WAIT_SECONDS = 7200     # a scheduled run waits up to 2 hours for a held lock
LOCK_POLL_SECONDS = 600      # checking every 10 minutes


def wanted_path(path: Path) -> Path:
    return path.with_name(path.name + WANTED)


def waiters(data_dir: Path, domain: str) -> List[str]:
    """Every live process other than this one waiting for the domain's lock, `pid <n> <holder>` each, in the
    order they began to wait. Several can wait at once, one line each in `<lock>.wanted`. A line keeps no time of
    its own, so the file's last change stands for it: a file not touched since the last boot names no live waiter,
    and an id whose process started after that change is another process's."""
    w = wanted_path(lock_path(data_dir, domain))
    text = _read(w) or ""
    written = _mtime(w)
    out = []
    for line in text.splitlines():
        match = _PID.match(line)
        if match is not None and int(match.group(1)) != os.getpid() and writer_alive(int(match.group(1)), written):
            out.append(line.strip())
    return out


def wanted_by(data_dir: Path, domain: str) -> Optional[str]:
    """Who is waiting for the domain's lock (the first live waiter in its `.wanted` file other than this process),
    or None."""
    found = waiters(data_dir, domain)
    return found[0] if found else None


# An edit of a `.wanted` file (one append, or one read-and-rewrite) takes milliseconds; a guard older than this was
# left by a process killed mid-edit and is taken over. Waiting for the guard gives up after WANTED_GUARD_WAIT and
# edits anyway: a lost or stale line costs one wrong "waiting", never a lock.
WANTED_GUARD_STALE = 10.0
WANTED_GUARD_WAIT = 5.0


def _wanted_guard(w: Path) -> Path:
    return w.with_name(w.name + ".edit")


@contextmanager
def _editing_wanted(w: Path) -> Iterator[None]:
    """One edit of `<lock>.wanted` at a time, across processes: a guard file made with O_EXCL, removed after."""
    guard = _wanted_guard(w)
    deadline = time.monotonic() + WANTED_GUARD_WAIT
    held = False
    while True:
        try:
            os.close(os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            held = True
            break
        except FileExistsError:
            age = _mtime(guard)
            if age is not None and time.time() - age > WANTED_GUARD_STALE:
                guard.unlink(missing_ok=True)
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        except OSError:
            break
    try:
        yield
    finally:
        if held:
            guard.unlink(missing_ok=True)


@contextmanager
def _wanting(path: Path, holder: str) -> Iterator[None]:
    """This process's line in `<lock>.wanted` while it waits, beside any other waiter's; taken out when it gets the
    lock or gives up, and the file removed when no line is left."""
    w = wanted_path(path)
    mine = f"pid {os.getpid()} {holder}"
    try:
        # Appended, so a second waiter never overwrites the first: each is still seen as waiting. Under the edit
        # guard, so a leaver's rewrite cannot drop the line.
        with _editing_wanted(w), w.open("a", encoding="utf-8") as f:
            f.write(mine + "\n")
    except OSError:
        pass
    try:
        yield
    finally:
        _unwant(w, mine)


def _unwant(w: Path, mine: str) -> None:
    """Take this process's line out of `<lock>.wanted`, and the lines of waiters that are gone with it."""
    try:
        # Read, filter and replace under the edit guard: without it a waiter appending between the read and the
        # move would lose its line, and two leavers at once could each write back the other's removed line.
        with _editing_wanted(w):
            lines = (_read(w) or "").splitlines()
            keep = [line for line in lines if line.strip() and line.strip() != mine
                    and (m := _PID.match(line)) is not None and _alive(int(m.group(1)))]
            # Written aside and moved into place, so a reader never sees half a file.
            if keep:
                aside = w.with_name(f"{w.name}.{os.getpid()}.tmp")
                aside.write_text("".join(f"{line}\n" for line in keep), encoding="utf-8")
                os.replace(aside, w)
            else:
                w.unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def lock_waiting(path: Path, holder: str, notify: Callable[[str], None] = _stderr,
                 wait: int = LOCK_WAIT_SECONDS, poll: int = LOCK_POLL_SECONDS,
                 sleep: Optional[Callable[[float], None]] = None) -> Iterator[None]:
    """`lock`, but a held lock is waited for, up to `wait` seconds, checked every `poll`; then LockHeld. Never
    takes a held lock. While it waits, `<lock>.wanted` says so (the backlog match gives way to it). `sleep` None is
    time.sleep (tests pass their own)."""
    pause = sleep or time.sleep
    waited = 0
    with ExitStack() as stack:
        wanting = ExitStack()
        with wanting:
            while True:
                try:
                    stack.enter_context(lock(path, holder, notify))
                    break
                except LockHeld as exc:
                    if waited >= wait:
                        raise LockHeld(f"{exc}; still held after {wait // 60} minutes") from None
                    if waited == 0:
                        wanting.enter_context(_wanting(path, holder))
                    # The line names what holds the lock.
                    notify(f"{_name(path)} is held by {held_by(path) or 'another process'}; waited {waited // 60} of "
                           f"{wait // 60} minutes, checking every {poll // 60} minutes")
                    pause(poll)
                    waited += poll
        yield


@contextmanager
def _recorded(data_dir: Path, domain: str, holder: str) -> Iterator[None]:
    _append_history(data_dir, domain, holder, "take")
    try:
        yield
    finally:
        _append_history(data_dir, domain, holder, "release")


@contextmanager
def locks(data_dir: Path, domains: Sequence[str], holder: str, notify: Callable[[str], None] = _stderr,
          wait: Optional[int] = None, poll: int = LOCK_POLL_SECONDS,
          sleep: Optional[Callable[[float], None]] = None) -> Iterator[None]:
    """Take the named locks, library first, then discovery, whatever order `domains` gives. `wait` None stops at once
    on a held lock; otherwise each lock is waited for (`lock_waiting`). A lock already taken is released when a later
    one cannot be had. Each take and release goes to the lock history.

    Raises:
        LockHeld: A lock is held (after `wait`, when given), or a pre-59 `ingest.lock` holder is alive.
    """
    unknown = [d for d in domains if d not in ORDER]
    if unknown:
        raise ValueError(f"unknown lock {unknown[0]!r}")
    data_dir.mkdir(parents=True, exist_ok=True)
    check_legacy(data_dir, notify)
    with ExitStack() as stack:
        for domain in (d for d in ORDER if d in domains):
            path = lock_path(data_dir, domain)
            if wait is None:
                stack.enter_context(lock(path, holder, notify))
            else:
                stack.enter_context(lock_waiting(path, holder, notify, wait, poll, sleep))
            stack.enter_context(_recorded(data_dir, domain, holder))
        yield


class Held:
    """The locks of one command, taken and released more than once: a Batch API route takes the library lock to
    queue and record its batch, releases it while polling, and takes it again (waiting) to write.
    `with Held(...)` takes them on entry and releases them on exit, whatever was released between."""

    def __init__(self, data_dir: Path, domains: Sequence[str], holder: str,
                 notify: Callable[[str], None] = _stderr) -> None:
        self.data_dir, self.domains, self.holder, self.notify = data_dir, tuple(domains), holder, notify
        self._stack: Optional[ExitStack] = None

    @property
    def held(self) -> bool:
        return self._stack is not None

    def take(self, wait: Optional[int] = None, poll: int = LOCK_POLL_SECONDS,
             sleep: Optional[Callable[[float], None]] = None) -> None:
        """Raises LockHeld as `locks` does."""
        if self._stack is not None:
            return
        stack = ExitStack()
        stack.enter_context(locks(self.data_dir, self.domains, self.holder, self.notify, wait, poll, sleep))
        self._stack = stack

    def release(self) -> None:
        if self._stack is not None:
            stack, self._stack = self._stack, None
            stack.close()

    def __enter__(self) -> "Held":
        self.take()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    def wait_unlocked(self, seconds: float, sleep: Optional[Callable[[float], None]] = None,
                      wait: int = LOCK_WAIT_SECONDS, poll: int = LOCK_POLL_SECONDS,
                      lock_sleep: Optional[Callable[[float], None]] = None) -> None:
        """Waits `seconds` holding no lock, then takes the locks again, waiting for them (up to `wait`) when
        another run took them meanwhile, as at the start. A scheduled run waiting hours for a usage window must not
        block a run started by hand. Call it only between sessions, when nothing is half-written.

        Raises:
            LockHeld: A lock is still held after `wait`; the locks are then not held.
        """
        self.release()
        (sleep or time.sleep)(seconds)
        self.take(wait=wait, poll=poll, sleep=lock_sleep)


def run_locked(data_dir: Path, domains: Sequence[str], holder: str, body: Callable[[], int],
               alert: Callable[[str], None], notify: Optional[Callable[[str], None]] = None) -> int:
    """`body()` under the named locks; a held lock is told through `alert` and returns EXIT_LOCK, as every command
    does on a held lock."""
    try:
        with locks(data_dir, domains, holder, notify or alert):
            return body()
    except LockHeld as exc:
        alert(str(exc))
        return EXIT_LOCK


# The signal handlers of the outermost signals_raise block in force, so an inner block (ingest and `experiment
# run` keep their own, for a call that does not come through cli.main) leaves them alone.
_RAISING: List[bool] = []


@contextmanager
def signals_raise() -> Iterator[None]:
    """SIGTERM and SIGHUP raise Interrupted for the duration, so cleanup runs as for Ctrl-C; the
    previous handlers come back after.

    Only the first signal raises. The scripts forward SIGTERM to their child, so a zotwise child can get it twice
    (through its process group and forwarded); a second raise would cut short the cleanup the first started, so
    later signals are noted and otherwise left alone, and logged as the block ends.

    Nested inside another such block, this does nothing: the outer block's handler already raises once, and a second
    handler of its own would raise again during the outer cleanup. A signal a parent set to be ignored stays
    ignored, and off the main thread, where handlers cannot be set, this does nothing."""
    if _RAISING or threading.current_thread() is not threading.main_thread():
        yield
        return
    raised: List[int] = []

    def handler(signum: int, frame: object) -> None:
        # Only noted here, logged as the block ends: a log write from a handler can interrupt one the signal cut
        # into on the same stream, and Python then raises "reentrant call" into the cleanup.
        raised.append(signum)
        if len(raised) == 1:
            raise Interrupted(signum)

    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    for s, h in previous.items():
        if h is not signal.SIG_IGN:
            signal.signal(s, handler)
    _RAISING.append(True)
    try:
        yield
    finally:
        _RAISING.pop()
        for s, h in previous.items():
            signal.signal(s, h if h is not None else signal.SIG_DFL)
        for again in raised[1:]:
            logging.getLogger(__name__).info("signal %d again while stopping; the stop went on", again)
