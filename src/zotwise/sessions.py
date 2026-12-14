"""Session settings, the live sessions and the worker pool.

Every model session starts through `ingest.extract.run_claude`, which reads the settings here: the timeout
(`session_timeout_minutes`, default 45) and the registry of live processes, so a Ctrl-C or a protected-path change can
stop every running session at once. `run_pool` runs up to `workers` sessions at once on threads. Only the calling
(parent) thread writes: workers return outcomes, `done` stores them. With one worker it is a plain loop in the calling
thread, so a one-worker run keeps the order and output of a plain sequential run.

Before each start the pool reads usage (`usage.Thresholds`) and starts nothing new at or over the task's caps; the run
then ends like a usage limit (exit 3). This holds for every subscription run, with one worker too:
the caps are the task's (`usage_caps.caps_for`), `--five-hour-max` and `--weekly-max` override them for one run, and
both at 100 turn the check off. A command typed by hand never waits; the scripts do.
"""

import logging
import os
import signal
import subprocess
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Generic, List, Optional, Sequence, TypeVar

from .usage import Thresholds
from .usage_caps import caps_for

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MINUTES = 45.0     # more than twice the longest session seen (19.7 minutes)
DEFAULT_WORKERS = 1
STOP_GRACE = 10.0                  # seconds a stopped session gets after SIGTERM before SIGKILL


@dataclass(frozen=True)
class Settings:
    """How sessions run. `thresholds` None: the built-in caps (`settings_for` always sets the task's)."""

    workers: int = DEFAULT_WORKERS
    timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES
    thresholds: Optional[Thresholds] = None
    usage_root: Optional[Path] = None      # where the session logs are read for usage (the data folder)
    # Caps passed as options (the scripts pass theirs): with one worker such a run goes through the pool; a run
    # typed by hand with one worker keeps its plain loop, which checks through `usage_stop`.
    caps_given: bool = False

    @property
    def pooled(self) -> bool:
        """Whether a run's sessions go through `run_pool` (several workers, or caps passed)."""
        return self.workers > 1 or self.caps_given

    def usage_check(self) -> Optional[Callable[[], Optional[str]]]:
        """The check before each start; None with no data folder to read or with both caps at 100."""
        rule = self.thresholds or Thresholds()
        if self.usage_root is None or rule.off:
            return None
        root = self.usage_root
        return lambda: rule.stop_reason(root)


_settings = Settings()
_settings_lock = threading.Lock()


def configure(settings: Settings) -> None:
    """Set how sessions run for this process (each command, from config and its options)."""
    global _settings
    with _settings_lock:
        _settings = settings
    _stopping.clear()       # a new command starts sessions again, whatever an earlier one in this process stopped


def current() -> Settings:
    return _settings


def thresholds_for(cfg: Any, task: str, five_hour_max: Optional[float] = None,
                   weekly_max: Optional[float] = None) -> Thresholds:
    """The task's caps from config (`[usage]`) with this run's options over them."""
    caps = caps_for(cfg, task).with_flags(five_hour_max, weekly_max)
    return Thresholds(caps.five_hour_max, caps.weekly_max, task, caps.five_hour_source, caps.weekly_source)


def settings_for(cfg: Any, task: str, workers: Optional[int] = None, five_hour_max: Optional[float] = None,
                 weekly_max: Optional[float] = None) -> Settings:
    """Settings from config (`session_workers`, `session_timeout_minutes`, the task's `[usage]` caps) and a command's
    options (`--workers`, `--five-hour-max`, `--weekly-max`), the options winning."""
    n = workers if workers is not None else int(getattr(cfg, "session_workers", DEFAULT_WORKERS))
    thresholds = thresholds_for(cfg, task, five_hour_max, weekly_max)
    return Settings(workers=max(1, n), timeout_minutes=float(getattr(cfg, "session_timeout_minutes",
                                                                     DEFAULT_TIMEOUT_MINUTES)),
                    thresholds=thresholds, usage_root=getattr(cfg, "data_dir", None),
                    caps_given=five_hour_max is not None or weekly_max is not None)


def caps_line(cfg: Any, task: str, route: str = "subscription", rule: Optional[Thresholds] = None) -> str:
    """The dry runs' line naming the task's caps in force and where each came from. `rule` is the run's
    own (`current().thresholds`, flags included) when given; max wait is the scripts' only."""
    if route == "batch_api":
        return f"usage caps ({task}): none on the Batch API route (it reads no subscription usage)"
    rule = rule or thresholds_for(cfg, task)
    if rule.off:
        return f"usage caps ({task}): off for this run (--five-hour-max 100 --weekly-max 100)"
    caps = caps_for(cfg, task)
    return (f"usage caps ({task}): 5-hour max {rule.five_hour_max:g}% ({rule.five_hour_source}), weekly max "
            f"{rule.weekly_max:g}% ({rule.weekly_source}), max wait {caps.max_wait_hours:g} h "
            f"({caps.max_wait_source}, scripts only); a run typed by hand stops at them")


# How a stop on a real usage-limit rejection starts. A stop at the task's own cap starts "usage threshold" and
# never falls back to the Batch API: only a real rejection may, and only when the step's fallback is on.
REAL_LIMIT = "usage or rate limit"


def real_limit(stopped: Optional[str]) -> bool:
    """Whether a run's stop line is a real usage-limit rejection (not a cap, not any other stop)."""
    return bool(stopped) and str(stopped).startswith(REAL_LIMIT)


def usage_stop() -> Optional[str]:
    """For a plain one-worker loop, the check `run_pool` makes before each start: None when the next
    session may start, else the stop line (the run then ends like a usage limit, exit 3)."""
    check = current().usage_check()
    return check() if check is not None else None


# ---- live sessions -----------------------------------------------------------------------------------------------

_live: Dict[int, "subprocess.Popen[bytes]"] = {}
_live_lock = threading.Lock()
# Set by kill_all (Ctrl-C, a signal, a protected-path change): a worker still preparing its session never starts it.
_stopping = threading.Event()


def stopping() -> bool:
    return _stopping.is_set()


def resume_starting() -> None:
    """A new pool clears the stop of an earlier one in this process."""
    _stopping.clear()


def register(proc: "subprocess.Popen[bytes]") -> None:
    with _live_lock:
        _live[proc.pid] = proc
    if _stopping.is_set():
        signal_group(proc, signal.SIGKILL)      # started just as the run stopped: it does not run


def unregister(proc: "subprocess.Popen[bytes]") -> None:
    with _live_lock:
        _live.pop(proc.pid, None)


def live_count() -> int:
    with _live_lock:
        return len(_live)


def signal_group(proc: "subprocess.Popen[bytes]", signum: int) -> None:
    """`signum` to the session's whole process group (it was started in a session of its own), or to the process when
    the group cannot be signalled."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(signum)
        except (ProcessLookupError, OSError):
            pass


def stop_group(proc: "subprocess.Popen[bytes]", grace: float = STOP_GRACE) -> threading.Timer:
    """SIGTERM to the group now, SIGKILL after `grace` unless it has exited; returns the timer (cancel it once the
    process is gone)."""
    signal_group(proc, signal.SIGTERM)
    timer = threading.Timer(grace, signal_group, (proc, signal.SIGKILL))
    timer.daemon = True
    timer.start()
    return timer


def kill_all() -> int:
    """SIGKILL every live session's group (Ctrl-C, a signal, a protected-path change). Returns how many."""
    _stopping.set()
    with _live_lock:
        procs = list(_live.values())
    for proc in procs:
        signal_group(proc, signal.SIGKILL)
    return len(procs)


# ---- the worker pool ---------------------------------------------------------------------------------------------

T = TypeVar("T")
R = TypeVar("R")

STOP_STARTING = "stop_starting"   # let running sessions finish, start nothing new
STOP_ALL = "stop_all"             # also stop the running sessions (a protected path changed)


@dataclass(frozen=True)
class Stop:
    kind: str
    reason: str


@dataclass
class PoolResult(Generic[T]):
    """How the queue went: why it stopped (None: it ran out), the items never started, whether running sessions were
    stopped, and the items finished after a STOP_ALL (their sessions were stopped)."""

    stopped: Optional[str] = None
    usage_stopped: bool = False
    not_started: List[T] = field(default_factory=list)
    killed: bool = False
    after_stop_all: List[T] = field(default_factory=list)


def run_pool(queue: Sequence[T], work: Callable[[T], R], done: Callable[[T, R], Optional[Stop]], workers: int = 1,
             before_start: Optional[Callable[[], Optional[str]]] = None,
             start: Optional[Callable[[T], None]] = None) -> "PoolResult[T]":
    """Run `work` over `queue`, up to `workers` at once. `start` (parent, before an item's work), `work` (a worker
    thread when workers > 1), `done` (parent, in finish order) returning a Stop or None. `before_start` returns why no
    new session may start (a usage threshold) or None. Starts follow queue order. `queue` may be a list that `done`
    appends to (summaries' split halves): new items run after the ones already queued."""
    result: PoolResult[T] = PoolResult()
    resume_starting()
    from .ingest.protected import forget_writes     # here: protected imports the lock, not this module
    forget_writes()                                 # a new run records its own writes only
    if workers <= 1:
        for i, item in enumerate(queue):
            if before_start is not None and (why := before_start()) is not None:
                result.stopped, result.usage_stopped, result.not_started = why, True, list(queue[i:])
                return result
            if start is not None:
                start(item)
            stop = done(item, work(item))
            if stop is not None:
                result.stopped, result.not_started = stop.reason, list(queue[i + 1:])
                return result
        return result
    return _parallel(queue, work, done, workers, before_start, start, result)


def _parallel(queue: Sequence[T], work: Callable[[T], R], done: Callable[[T, R], Optional[Stop]], workers: int,
              before_start: Optional[Callable[[], Optional[str]]], start: Optional[Callable[[T], None]],
              result: "PoolResult[T]") -> "PoolResult[T]":
    running: Dict["Future[R]", int] = {}
    nxt, starting = 0, True
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="session") as pool:
        try:
            while True:
                while starting and nxt < len(queue) and len(running) < workers:
                    if before_start is not None and (why := before_start()) is not None:
                        starting, result.usage_stopped = False, True
                        result.stopped = result.stopped or why
                        break
                    item = queue[nxt]
                    if start is not None:
                        start(item)
                    running[pool.submit(work, item)] = nxt
                    nxt += 1
                if not running:
                    break
                finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
                # Several at once: in queue order, so the outcome does not depend on thread timing.
                error: Optional[BaseException] = None
                for fut in sorted(finished, key=lambda f: running[f]):
                    i = running.pop(fut)
                    if result.killed:
                        result.after_stop_all.append(queue[i])
                    failure = fut.exception()
                    if failure is not None:
                        error = error or failure      # raised once the others that finished are stored
                        continue
                    stop = done(queue[i], fut.result())
                    if stop is None:
                        continue
                    starting = False
                    result.stopped = result.stopped or stop.reason
                    if stop.kind == STOP_ALL and not result.killed:
                        result.killed = True
                        kill_all()
                if error is not None:
                    raise error
        except BaseException:
            # Ctrl-C, a signal or an error in the parent: no session outlives the run.
            kill_all()
            for fut in running:
                fut.cancel()
            raise
    result.not_started = list(queue[nxt:])
    return result


def with_workers(settings: Settings, workers: Optional[int]) -> Settings:
    return settings if workers is None else replace(settings, workers=max(1, workers))
