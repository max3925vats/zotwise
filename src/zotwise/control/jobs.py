"""Starting, watching and stopping control jobs: the one place the app, a chat and `zotwise control` start
zotwise actions through.

A start is checked before anything runs, and refused with one plain line when: the caller may not start the action
(a chat starts only read-only actions and dry runs), it would reach the Batch API or another paid API without
permission, a lock it needs is held (the holder named), or the usage caps of its model task are reached. A model
action with a route option and none chosen gets `--route subscription` on its command line; one started without
Batch API permission also runs with `ZOTWISE_SUBSCRIPTION_ONLY=1` (subscription_only.py), so no config setting
moves it to a paid route.

A short action runs here (two minutes at most) and its output is returned; one cut off by that limit is ended with
everything it started, and what it printed so far is returned. A long one starts detached, in its own
session with stdin from /dev/null and output to `<data_dir>/logs/control/<job id>.log`, and keeps running when the
app or chat that started it closes. Every start, refusal and stop is one line of
`<data_dir>/logs/control/actions.jsonl`.
"""

import contextlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..config import REPO_ROOT, Config
from ..lock import DISCOVERY, LIBRARY, Interrupted, held_by, legacy_holder, lock_path
from ..sessions import thresholds_for
from ..legacy_names import env_names
from ..subscription_only import ENV as SUBSCRIPTION_ONLY
from .actions import ActionError, find
from .model import BATCH_ROUTE, Action, default_prefix, script_prefix
from .params import ParamError
from . import records

__all__ = ["CALLERS", "Launch", "Outcome", "job_log", "jobs", "start", "stop"]

CALLERS = ("app", "chat", "cli")
SHORT_TIMEOUT = 120
# A long action a chat dry-runs runs in the foreground, since it records no job to follow; the weekly run's check
# is the one such action and ends well within this.
LONG_FOREGROUND_TIMEOUT = 600
STOP_WAIT = 10.0
# After a timed-out run's group is ended, how long what is left of its output is read: a child that put itself in
# a session of its own outlives the group and may keep the pipes open, and the caller (a chat's dry run) waits.
DRAIN_TIMEOUT = 5.0
_DOMAINS = {"none": (), "library": (LIBRARY,), "discovery": (DISCOVERY,), "both": (LIBRARY, DISCOVERY)}


@dataclass(frozen=True)
class Launch:
    """How commands run. Tests give fake prefixes so no real zotwise command ever starts."""

    zotwise: Tuple[str, ...] = ()
    script: Tuple[str, ...] = ()
    python: str = sys.executable
    short_timeout: float = SHORT_TIMEOUT
    extra_env: Tuple[Tuple[str, str], ...] = ()

    def prefix_for(self, action: Action) -> List[str]:
        if action.program == "zotwise":
            return list(self.zotwise or default_prefix())
        return list(self.script or script_prefix())


@dataclass
class Outcome:
    """What a start or stop did: refused, planned (checked, not run), ran (short), timed_out (a short run that
    did not finish in time, so the command ran partly), started (long) or stopped."""

    outcome: str
    message: str
    action: str = ""
    argv: List[str] = field(default_factory=list)
    job_id: Optional[str] = None
    code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"schema": 1, **self.__dict__}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _paid_refusal(action: Action, checked: Mapping[str, Any], caller: str, allow_batch: bool) -> Optional[str]:
    """Why this start may not reach a paid API, or None."""
    if allow_batch and caller == "chat":
        return "a chat never starts Batch API work; start it from the app"
    if allow_batch or action.kind == "read":
        return None
    if action.paid == "always":
        return (f"{action.name} sends paid API requests; start it from the app with the Batch API allowed, or "
                f"from the terminal")
    if BATCH_ROUTE in (checked.get("route"), checked.get("fallback")):
        return "the Batch API route costs money; start it from the app with the Batch API allowed"
    return None


def _lock_refusal(cfg: Config, action: Action) -> Optional[str]:
    """The holder of a lock this action needs (its command and since when), or None."""
    legacy = legacy_holder(cfg.data_dir)
    if legacy and action.locks != "none":
        return f"the old single lock is held by {legacy}; wait for that run to end"
    for domain in _DOMAINS[action.locks]:
        path = lock_path(cfg.data_dir, domain)
        holder = held_by(path)
        if holder is None:
            continue
        try:
            since = datetime.fromtimestamp(path.stat().st_mtime).astimezone().strftime("%Y-%m-%d %H:%M")
        except OSError:
            since = "an unknown time"
        return (f"the {domain} lock is held by {holder.removeprefix('pid ').split(' ', 1)[-1]} (since {since}); "
                f"wait for it to end or stop it")
    return None


def _usage_refusal(cfg: Config, action: Action, checked: Mapping[str, Any], allow_batch: bool) -> Optional[str]:
    """The usage caps of the action's task, with its own cap options over them, when reached; None otherwise. A
    start on the Batch API reads no subscription usage."""
    if action.model_task is None or not action.cap_at_start or (allow_batch and checked.get("route") == BATCH_ROUTE):
        return None
    five, weekly = checked.get("five_hour_max"), checked.get("weekly_max")
    rule = thresholds_for(cfg, action.model_task, float(five) if five is not None else None,
                          float(weekly) if weekly is not None else None)
    # The hint to pass the cap for one run only helps an action that takes the cap options.
    takes = any(q.name in ("five_hour_max", "weekly_max") for q in action.all_params())
    return None if rule.off else rule.stop_reason(cfg.data_dir, flag=takes)


def _forced(action: Action, checked: Mapping[str, Any]) -> List[str]:
    """`--route subscription` for an action with a route option when the caller chose none, as the option's own
    help and the app's "your subscription" say: a start with Batch API permission too, whose fallback alone may be
    the Batch API (backlog triage refuses to run with no route, and weekly triage would read triage_mode), and a
    check that keeps the route option (a script refuses to check without one)."""
    if "route" in checked:
        return []
    if action.kind == "read":
        keeps_route = any(q.name == "route" for q in action.all_params())
        return ["--route", "subscription"] if keeps_route else []
    if action.paid != "route":
        return []
    return ["--route", "subscription"]


def _env(allow_batch: bool, launch: Launch) -> Dict[str, str]:
    env = dict(os.environ)
    # The old name too, so an inherited one cannot turn a run with Batch API permission subscription-only.
    for name in env_names(SUBSCRIPTION_ONLY):
        env.pop(name, None)
    if not allow_batch:
        env[SUBSCRIPTION_ONLY] = "1"
    env.update(dict(launch.extra_env))
    return env


def _job_id(data_dir: Path, name: str, now: datetime) -> str:
    base = f"{now.strftime('%Y%m%dT%H%MZ')}-{name.lower()}"
    folder = records.job_dir(data_dir)
    candidate, n = base, 1
    while (folder / f"{candidate}.json").exists():
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def _log(cfg: Config, caller: str, action: str, params: Mapping[str, Any], outcome: Outcome, now: datetime) -> None:
    records.append_action(cfg.data_dir, {"time": now.isoformat(timespec="seconds"), "caller": caller,
                                         "action": action, "params": dict(params), "outcome": outcome.outcome,
                                         "message": outcome.message, "job_id": outcome.job_id})


def start(cfg: Config, name: str, params: Mapping[str, Any], caller: str, allow_batch: bool = False,
          execute: bool = True, launch: Optional[Launch] = None, now: Optional[datetime] = None,
          record: bool = True, foreground: bool = False) -> Outcome:
    """Check one start and, with `execute`, run it. Never raises for a refusal: the Outcome says why.

    Without `execute` it is a check: nothing is written, not even the action log. Without `record` (the chat's
    dry run, which must stay read-only) it runs the action to its end in the foreground, a long one too, and
    writes no action line and no job record. With `foreground` (the app's review, showing a dry-run twin's text) a
    read action runs to its end in the foreground, a long one too, with its action line and no job; a write action
    is refused, since only a job can be watched and stopped."""
    launch = launch or Launch()
    when = now or _now()
    # A write action never runs in the foreground; a check (no `execute`) answers as the start would.
    refusal = _foreground_refusal(name) if foreground else None
    if not (execute and record):
        if refusal is not None:
            return refusal
        return _start(cfg, name, params, caller, allow_batch, execute, launch, when, detach=False)
    try:
        records.prune_actions(cfg.data_dir, when)
    except OSError:
        pass
    try:
        if refusal is not None:
            result = refusal
        else:
            result = _start(cfg, name, params, caller, allow_batch, execute, launch, when, detach=not foreground)
    except (KeyboardInterrupt, Interrupted) as exc:
        # The command was ended with this start (_run_short); the stop is recorded as any end is, then goes on up
        # to the command line's own stop line and exit code.
        why = "Ctrl-C" if isinstance(exc, KeyboardInterrupt) else str(exc)
        _log(cfg, caller, name, params, Outcome("stopped", f"{name} stopped by {why} while it ran; the command was "
                                                           f"ended and may have changed things", name), when)
        raise
    _log(cfg, caller, name, params, result, when)
    return result


def _foreground_refusal(name: str) -> Optional[Outcome]:
    try:
        kind = find(name).kind
    except ActionError:
        return None             # _start refuses an unknown name with its own message
    if kind == "read":
        return None
    return Outcome("refused", f"{name} changes things, so it starts as a job, not in the foreground; only a read "
                              f"action or dry run runs in the foreground", name)


def _start(cfg: Config, name: str, params: Mapping[str, Any], caller: str, allow_batch: bool, execute: bool,
           launch: Launch, now: datetime, detach: bool = True) -> Outcome:
    if caller not in CALLERS:
        return Outcome("refused", f"unknown caller {caller!r}; one of {', '.join(CALLERS)}", name)
    try:
        action = find(name)
    except ActionError as exc:
        return Outcome("refused", str(exc), name)
    if action.parked:
        return Outcome("refused", f"{name} is parked and cannot be started: {action.parked}", name)
    if caller == "chat" and not action.chat:
        return Outcome("refused", f"{name} is not started from a chat: a chat runs only read-only actions and dry "
                                  f"runs. Start it from the zotwise app or the terminal.", name)
    try:
        _, checked = action.argv(params, cfg.control.as_dict(), [])
    except ParamError as exc:
        return Outcome("refused", str(exc), name)
    for why in (_paid_refusal(action, checked, caller, allow_batch), _lock_refusal(cfg, action),
                _usage_refusal(cfg, action, checked, allow_batch)):
        if why:
            return Outcome("refused", why, name)
    argv, _ = action.argv(params, cfg.control.as_dict(), launch.prefix_for(action),
                          _forced(action, checked))
    if not execute:
        return Outcome("planned", f"would run: {' '.join(argv)}", name, argv)
    env = _env(allow_batch, launch)
    if not action.long:
        return _run_short(action, argv, env, launch)
    if not detach:
        return _run_short(action, argv, env, launch, LONG_FOREGROUND_TIMEOUT)
    return _run_long(cfg, action, checked, argv, env, caller, allow_batch, launch, now)


def _run_short(action: Action, argv: List[str], env: Dict[str, str], launch: Launch,
               timeout: Optional[float] = None) -> Outcome:
    limit = launch.short_timeout if timeout is None else timeout
    # Its own process group, so a timeout ends what it started too: `uv run` and the scripts run zotwise as a
    # child of their own, which would otherwise keep running (and keep the output pipes open) after the timeout.
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=env, cwd=REPO_ROOT, start_new_session=True)
    except OSError as exc:
        return Outcome("refused", f"could not run {argv[0]}: {exc}", action.name, argv)
    try:
        out, err = proc.communicate(timeout=limit)
    except (KeyboardInterrupt, Interrupted):
        # Ctrl-C or a stop signal while waiting: the command runs in a session of its own, so it would go on unseen
        # with its output pipe gone. It is ended with its group before the stop goes on.
        _kill_group(proc)
        with contextlib.suppress(Exception):
            _drain(proc)
        raise
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        # What it printed before the timeout is kept: it says how far the command got.
        out, err = _drain(proc)
        # Not "refused": the command did start, so some of its work may be done.
        return Outcome("timed_out", f"{action.name} timed out after {limit:g} s; the command ran partly and may "
                                    "have changed things", action.name, argv, stdout=out, stderr=err)
    return Outcome("ran", f"{action.name} exited {proc.returncode}", action.name, argv, code=proc.returncode,
                   stdout=out, stderr=err)


def _drain(proc: "subprocess.Popen[str]") -> Tuple[str, str]:
    """What the ended run printed, read for DRAIN_TIMEOUT seconds at most; past that, what was read so far, and
    the pipes are closed so nothing waits on them."""
    try:
        out, err = proc.communicate(timeout=DRAIN_TIMEOUT)
        return out or "", err or ""
    except subprocess.TimeoutExpired as exc:
        # The partial output comes as bytes, whatever the text mode.
        def text(raw: Any) -> str:
            return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        # Reap the killed child, so it does not stay a zombie; its escaped children are not ours to wait for.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1)
        return text(exc.stdout), text(exc.stderr)


def _kill_group(proc: "subprocess.Popen[str]") -> None:
    """SIGKILL to a timed-out run's whole process group; a group already gone is fine. Should the group refuse the
    signal, the direct child is still ended."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        proc.kill()


def _run_long(cfg: Config, action: Action, checked: Mapping[str, Any], argv: List[str], env: Dict[str, str],
              caller: str, allow_batch: bool, launch: Launch, now: datetime) -> Outcome:
    job_id = _job_id(cfg.data_dir, action.name, now)
    log = records.job_log_path(cfg.data_dir, job_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    records.job_dir(cfg.data_dir).mkdir(parents=True, exist_ok=True)
    wrapped = [launch.python, "-m", "zotwise.control.wrapper", str(records.exit_path(cfg.data_dir, job_id)), "--",
               *argv]
    try:
        with log.open("ab") as out:
            proc = subprocess.Popen(wrapped, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    env=env, cwd=REPO_ROOT, start_new_session=True, preexec_fn=_ignore_stops)
    except OSError as exc:
        return Outcome("refused", f"could not start {argv[0]}: {exc}", action.name, argv)
    records.save_job(cfg.data_dir, {
        "id": job_id, "action": action.name, "params": dict(checked), "argv": argv, "caller": caller,
        "allow_batch": allow_batch, "pid": proc.pid, "pgid": proc.pid, "started": now.isoformat(timespec="seconds"),
        "process_start": _start_of(proc.pid), "log": str(log)})
    return Outcome("started", f"started {action.name} as job {job_id}; its log is {log}", action.name, argv,
                   job_id=job_id)


def _ignore_stops() -> None:
    """The wrapper starts with SIGTERM and SIGINT ignored, before Python even loads: a stop sent right after the
    start would otherwise end the wrapper before it set this itself, and no exit code would be recorded. Ignored
    signals stay ignored across exec; the wrapper gives its command the default handlers back."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _start_of(pid: int) -> Optional[str]:
    """The new process's start time, read again briefly if `ps` does not list it yet."""
    for _ in range(20):
        found = records.process_start(pid)
        if found:
            return found
        time.sleep(0.05)
    return None


def stop(cfg: Config, job_id: str, caller: str = "app", wait: float = STOP_WAIT,
         now: Optional[datetime] = None) -> Outcome:
    """SIGTERM to a running control job's process group. Only jobs control started are touched: never a
    launchd run or one typed in a terminal."""
    when = now or _now()
    result = _stop(cfg, job_id, caller, wait)
    _log(cfg, caller, "stop", {"job_id": job_id}, result, when)
    return result


def _stop(cfg: Config, job_id: str, caller: str, wait: float) -> Outcome:
    if caller == "chat":
        return Outcome("refused", "a chat does not stop jobs; stop it from the app or the terminal", job_id=job_id)
    job = records.load_job(cfg.data_dir, job_id)
    if job is None:
        return Outcome("refused", f"no control job {job_id!r}; `zotwise control jobs` lists them", job_id=job_id)
    if not job.running:
        return Outcome("refused", f"job {job_id} is not running ({job.state})", job.record.get("action", ""),
                       job_id=job_id)
    try:
        records.stop_path(cfg.data_dir, job_id).touch()
        os.killpg(int(job.record["pgid"]), signal.SIGTERM)
    except (OSError, KeyError, ValueError) as exc:
        return Outcome("refused", f"could not signal job {job_id}: {exc}", job_id=job_id)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and job.running:
        time.sleep(0.1)
    if job.running:
        action = str(job.record.get("action", ""))
        # Only the weekly run has a known reason to take a while; any job can hang in its cleanup, and a second
        # stop only sends the same signal again, so the way to end it at once is named.
        why = " (a weekly run stops its step and writes its note first)" if action == "weekly_run.now" else ""
        return Outcome("stopped", f"sent the stop to job {job_id}; it is still ending{why}. A stop again sends the "
                                  f"same signal; to end it at once: kill -9 -{job.record['pgid']}", action,
                       job_id=job_id)
    return Outcome("stopped", f"job {job_id} ended at {job.ended or 'now'} with code {job.exit_code}",
                   job.record.get("action", ""), job_id=job_id, code=job.exit_code)


def jobs(cfg: Config, limit: int = 20) -> List[Dict[str, Any]]:
    return [j.describe() for j in records.list_jobs(cfg.data_dir, limit)]


def job_log(cfg: Config, job_id: str, lines: int = 50) -> Optional[str]:
    """The last lines of a job's log, or None for an unknown job."""
    job = records.load_job(cfg.data_dir, job_id)
    if job is None:
        return None
    try:
        text = records.job_log_path(cfg.data_dir, job_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-max(lines, 1):])

