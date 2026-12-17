"""The Sunday run's triage within its usage caps.

`discovery run` reads usage with `[usage.triage]`'s caps before triage starts, and the triage pool checks before
every session (sessions.py). On the subscription route:

- weekly cap reached, before or during triage: no (more) triage that day and no Batch API fallback for it; the
  note says `Triage skipped: weekly usage N% (cap M%); the candidates wait for next Sunday`, and so does the
  notification. They stay due (triage/inputs.py `due_rows` keeps every weekly candidate with no triage row).
- 5-hour cap reached: wait inside the run until the reset plus 2 minutes, at most `max_wait_hours` in all, then go
  on. Over the max wait: skipped as at the weekly cap, with the reason. The run lets go of its locks while waiting
  (`sleep` is then the command's pause, which takes them again after it), so a run started by hand is not blocked
  for hours.
- an actual usage-limit rejection (not a cap) keeps `triage_fallback` as before.
- the locks still held by another run when the wait ends (past the lock wait): triage stops there with exit 5 and
  the run ends as a hand stop does (sunday.py `hand_stop`): no note, and a line saying what to run later.

Only the scheduled run (scripts/discovery_run.sh, `--scheduled`) waits and skips like this. A run typed by hand or
started from the app stops at once at a cap, before or during triage, with exit 3: someone is there to run
`discovery triage` and `discovery note` later, and a hand run holding both locks for hours would block them.

The Batch API route reads no subscription usage and runs as before.
"""

import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence, TextIO

from .. import sessions
from ..config import Config
from ..console import say
from ..exit_codes import EXIT_LOCK
from ..ingest.extract import Extractor, run_claude
from ..lock import LOCK_WAIT_SECONDS, LockHeld
from ..usage import decide, reading
from ..usage_caps import caps_for
from .triage.run import BATCH_API
from .triage.command import triage_step_why
from .triage.run import TriageOptions

__all__ = ["SKIPPED", "SundayTriage", "sunday_triage"]

SKIPPED = "Triage skipped"
WAIT_FOR = "the candidates wait for the next discovery run"
CAP_STOP = "usage threshold"        # how sessions.py words a stop at a cap
# Rounds of read, wait and triage; each cap stop is followed by a wait or a skip, so this only guards a loop.
MAX_ROUNDS = 12


HAND_STOP_CODE = 3                  # a usage cap, as every command exits at one
LOCKS_NOT_BACK = "could not take the locks back after the usage wait"
# How long the run waited for them, said wherever the give-up is: each lock is waited for in turn.
LOCK_WAIT_SAID = (f"the lock wait is up to {LOCK_WAIT_SECONDS // 3600:g} hours per lock, "
                  f"{2 * LOCK_WAIT_SECONDS // 3600:g} for the two")


@dataclass(frozen=True)
class SundayTriage:
    """Triage's exit code, why it stopped (empty when it did not), and the note line when it was skipped.
    `hand_stop`: the run stops with no note: a run by hand at a cap, or a scheduled run whose locks another run
    still held after its usage wait (exit 5)."""

    code: int
    stopped: str = ""
    skipped: str = ""
    hand_stop: bool = False


def skip_line(d: Dict[str, Any], r: Dict[str, Any], five_max: float, weekly_max: float, max_wait: float) -> str:
    """The note's line for a triage skipped at a cap, from `usage.decide`'s stop."""
    if d["reason"] == "weekly":
        if r["rejected"] and r["type"].startswith(("seven_day", "overage")):
            why = f"weekly usage limit reached ({r['type']} rejected)"
        else:
            why = f"weekly usage {r['seven_day']['pct']:g}% (cap {weekly_max:g}%)"
    elif d["reason"] == "max_wait":
        why = (f"5-hour usage {r['five_hour']['pct']:g}% (cap {five_max:g}%), its reset {d['wait'] / 3600:.1f} h "
               f"away, over max_wait_hours {max_wait:g}")
    else:
        why = f"usage: {d['message']}"
    return f"{SKIPPED}: {why}; {WAIT_FOR}"


def sunday_triage(cfg: Config, conn: Any, items: Sequence[Dict[str, Any]], run_id: str, out: Optional[TextIO],
                  extractor: Extractor = run_claude, client_factory: Optional[Any] = None,
                  version: Optional[str] = None, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.time, wait: bool = True) -> SundayTriage:
    """Step 4 of the Sunday run (sunday.py): triage within `[usage.triage]`, waiting out the 5-hour window and
    skipping at the weekly cap (module docstring). Without `wait` (a run by hand) a cap stops it at once with
    exit 3. `sleep` and `clock` are the tests'."""
    opts = TriageOptions()
    if cfg.triage_mode == BATCH_API:
        code, stopped = triage_step_why(cfg, conn, items, run_id, opts, out, extractor, client_factory,
                                        version=version)
        return SundayTriage(code, stopped)
    caps = caps_for(cfg, "triage")
    # --five-hour-max and --weekly-max of `discovery run` (sessions.settings_for) win over the config's caps.
    rule = sessions.current().thresholds or sessions.thresholds_for(cfg, "triage")
    waited = 0.0
    say(f"Triage caps: 5-hour max {rule.five_hour_max:g}%, weekly max {rule.weekly_max:g}%, "
        f"max wait {caps.max_wait_hours:g} h ([usage.triage] or [usage])", out)
    for _ in range(MAX_ROUNDS):
        now = clock()
        r = reading(cfg.data_dir, now)
        left = max(caps.max_wait_hours - waited / 3600, 0.0)
        d = decide(r, rule.five_hour_max, rule.weekly_max, left, now)
        if not wait and d["action"] in ("wait", "stop"):
            why = f"usage cap: {d['message']}"
            say(why, out)
            return SundayTriage(HAND_STOP_CODE, why, hand_stop=True)
        if d["action"] == "wait":
            # The process's id, so the screens read a wait whose process is gone (killed, no end line) as over.
            say(f"wait {d['wait']} s (pid {os.getpid()}): {d['message']}", out)
            # Whatever triage wrote is committed before the locks are let go for the wait.
            if conn is not None:
                conn.commit()
            held = ""
            try:
                sleep(d["wait"])
            except LockHeld as exc:
                held = str(exc)
            if held:
                # The pause let go of both locks and another run kept them past the lock wait: what triage stored
                # is committed, and the run ends as a hand stop does (exit 5), with no note, saying what to run.
                # Said once, by the stop line the caller writes with this reason.
                why = f"{LOCKS_NOT_BACK} ({held}; {LOCK_WAIT_SAID})"
                return SundayTriage(EXIT_LOCK, why, hand_stop=True)
            waited += d["wait"]
            continue
        if d["action"] == "stop":
            line = skip_line(d, r, rule.five_hour_max, rule.weekly_max, caps.max_wait_hours)
            say(line, out)
            return SundayTriage(0, "", line)
        code, stopped = triage_step_why(cfg, conn, items, run_id, opts, out, extractor, client_factory,
                                        version=version)
        if not stopped.startswith(CAP_STOP):
            return SundayTriage(code, stopped)
        if not wait:
            return SundayTriage(HAND_STOP_CODE, stopped, hand_stop=True)
        # A cap reached during triage: read again, then wait or skip.
    return SundayTriage(0, "", f"{SKIPPED}: usage still at a cap after {MAX_ROUNDS} readings; {WAIT_FOR}")
