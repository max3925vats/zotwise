"""How a run or a control job ended, as one word every screen colours by, with a short why.

The four words: running, finished (including a run that had nothing to do), stopped (it ended partway and nothing
broke: a usage cap, a lock another run held, a signal, a stop by hand, a process that vanished with no end line)
and error (something broke). Each is read from what the run records, by the record's own shape: the weekly script's
end line and the step lines before it, the auto run's last `done:` / `stop:` / `end:` line, the discovery run's
outcome parts, a job's exit code. Never from words that happen to appear in an outcome: the auto run's "nothing
extracted (queue empty, or only held or failing papers left)" is a finished run, though it says "failing".
"""

import re
from signal import Signals
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from ..discovery.outcome import failed_feeds, feed_names
from ..auto_log import GIVING_WAY, is_hold
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK

__all__ = ["RESULTS", "auto_result", "discovery_result", "job_result", "exit_line", "log_result", "partial_why", "weekly_result",
           "with_result"]

RESULTS = ("running", "finished", "stopped", "error")

Result = Tuple[str, str]

_STAMP = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)? ")
_SIGNAL = re.compile(r"\b(SIG[A-Z]+)\b")
_EXITED = re.compile(r"zotwise exited (\d+)")
# A weekly step line: `2026-12-16 19:07:25 consolidate: stopped (zotwise consolidate exited 1; see its run log)`.
_STEP_STOPPED = re.compile(r"^(\w+): (?:stopped|partial) \((.*)\)\s*$")
# The weekly end line of a run a step broke: `failed (consolidate exited 1)`, perhaps with `; stopped during the
# note by SIGTERM` after it.
_WEEKLY_FAILED = re.compile(r"^failed \((\w+) exited (\d+)\)")
# The why of a weekly step that ended on an exit code, as the script words it: `zotwise consolidate exited 1; ...`
# (a command step), `zotwise exited 1; ...` (zotwise under auto_run.sh) or `auto_run.sh exited 1`. Runs from before
# the failed end line recorded such a step as stopped and ended `end: stopped`; the code still tells breakage apart.
_STEP_EXITED = re.compile(r"^(?:zotwise (?:\w+ )?|auto_run\.sh )exited (\d+)\b")
# A weekly step line of a step that broke: `render: failed (zotwise all exited 1; see its run log)`.
_STEP_FAILED = re.compile(r"^(\w+): failed \((.*)\)\s*$")
# A consolidate the session refused partway (a safety refusal, not breakage): the weekly script's own why, or, in
# runs from before it, the parts line naming the part refused (`parts 4 of 10 applied; part 5 refused`).
REFUSED_PARTWAY = "consolidate refused partway"
_PART_REFUSED = re.compile(r"(?:^|; )part \d+ refused\b")
WHY_MAX = 80


def _text(line: str) -> str:
    return _STAMP.sub("", line, count=1).strip()


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= WHY_MAX else text[:WHY_MAX - 3].rstrip() + "..."


def _cap_why(text: str) -> Optional[str]:
    """`weekly usage cap` or `5-hour usage cap` when the text is a usage threshold's message, else None. The
    messages come from one place (usage.py), so their shapes are fixed."""
    if "weekly cap reached" in text or re.search(r"weekly [\d.]+% >= ", text):
        return "weekly usage cap"
    if re.search(r"5-hour [\d.]+% >= ", text) or ("5-hour" in text and "no reset time" in text):
        return "5-hour usage cap"
    return None


def _code(code: int) -> Result:
    """A zotwise exit code as a result. 3 and 5 are stops that wait or give way, never breakage; a shell's
    128 + signal is a stop by that signal. A stop's why is its outcome words, as a job's line prints them."""
    if code == EXIT_OK:
        return "finished", "exit 0"
    if code == EXIT_LIMIT:
        return "stopped", "stopped at a usage cap"
    if code == EXIT_LOCK:
        return "stopped", "stopped: another run holds the lock"
    if code > 128:
        try:
            return "stopped", f"stopped by {Signals(code - 128).name}"
        except ValueError:
            return "stopped", f"stopped by a signal (exit {code})"
    # EXIT_STOP, EXIT_UNREACHABLE, EXIT_UNSET and any code zotwise does not use: something broke.
    return "error", f"exit {code}"


def job_result(running: bool, exit_code: Optional[int]) -> Result:
    """A control job: from its exit code; one that ended with none (killed before its wrapper could write it)
    reads stopped."""
    if running:
        return "running", "running"
    if exit_code is None:
        return "stopped", "ended without an exit code"
    return _code(exit_code)


def weekly_result(state: Optional[str], end: Optional[str], block: Sequence[str]) -> Result:
    """The weekly run's last block. `state` is the block's (running, unknown, stopped, ended), `end` its end
    line's outcome. The script's outcomes are `completed`, `stopped` (a step stopped; the first such step line
    says why), `failed (<step> exited N)` (a step broke), `stopped (SIGTERM)`, `<outcome>; stopped during the note
    by SIGTERM` and `failed` (the report could not be read). An old `stopped` whose step ended on exit 1, 2 or 4
    is read as the error it was."""
    if state in ("running", "unknown"):
        return "running", "running" if state == "running" else "no end line yet"
    if state == "stopped" or not end:
        return "stopped", "no end line; its process is gone"
    if end == "completed":
        return "finished", "completed"
    failed = _WEEKLY_FAILED.match(end)
    if failed:
        if failed.group(1) == "consolidate" and _refused_partway(block):
            # A run from before a refusal read stopped: its refusal's exit 1 failed it. Another step that broke
            # still makes it an error.
            for found in (_STEP_FAILED.match(_text(line)) for line in block):
                exited = _STEP_EXITED.match(found.group(2)) if found else None
                if found and exited:
                    return "error", f"{found.group(1)} exited {exited.group(1)}"
            return "stopped", REFUSED_PARTWAY
        # Before the signal test: a failure stays an error when a signal came during the note after it.
        return "error", f"{failed.group(1)} exited {failed.group(2)}"
    signal = _SIGNAL.search(end)
    if end.startswith("stopped (SIG") or "stopped during the note by" in end:
        return "stopped", f"stopped by {signal.group(1)}" if signal else "stopped by a signal"
    if end == "stopped":
        steps = [m for m in (_STEP_STOPPED.match(_text(line)) for line in block) if m]
        for found in steps:
            exited = _STEP_EXITED.match(found.group(2))
            if exited and _code(int(exited.group(1)))[0] == "error":
                return "error", f"{found.group(1)} exited {exited.group(1)}"
        if steps:
            if _refused(steps[0]):
                return "stopped", REFUSED_PARTWAY
            # The first stopped step's why up to its first `; `: the rest points at a log the run's own Open log
            # reaches.
            step, why = steps[0].group(1), steps[0].group(2).split("; ", 1)[0]
            return "stopped", _short(f"{step}: {_cap_why(why) or why}")
        return "stopped", "a step stopped"
    if end == "failed":
        return "error", "failed: the report could not be read"
    return "error", _short(end)


def _refused(found: "re.Match[str]") -> bool:
    """Whether a stopped or partial weekly step line is a consolidate the session refused partway."""
    why = found.group(2)
    return found.group(1) == "consolidate" and (why.startswith(REFUSED_PARTWAY) or bool(_PART_REFUSED.search(why)))


def _refused_partway(block: Sequence[str]) -> bool:
    return any(found and _refused(found) for found in (_STEP_STOPPED.match(_text(line)) for line in block))


def auto_result(block: Sequence[str], live: bool) -> Result:
    """The auto run's newest block (scripts/auto_run.sh and scripts/auto_backlog.sh share its log). Its last line
    is `done: ...` (finished, nothing to do included), `stop: ...` (why it stopped, sorted by the line's own
    form) or `end: stopped (SIGTERM)`; with none of those the run is still going while `live`, perhaps giving way
    to a weekly run."""
    last = _text(block[-1]) if block else ""
    head, _, rest = last.partition(": ")
    if head == "done":
        return "finished", _done_why(rest)
    if head == "end":
        signal = _SIGNAL.search(rest)
        if rest.startswith("stopped"):
            return "stopped", f"stopped by {signal.group(1)}" if signal else "stopped"
        return "error", _short(rest)
    if head == "stop":
        return _stop(rest)
    if live:
        return "running", GIVING_WAY if block and is_hold(block[-1]) else "running"
    return "stopped", "no end line; its process is gone"


def _done_why(rest: str) -> str:
    if rest.startswith("exit 0 and nothing extracted"):
        return "nothing extracted"
    if rest.startswith("exit 0 and no batch run"):
        return "nothing due"
    total = re.match(r"(--(?:usd-)?total \S+ reached)", rest)
    if total:
        return total.group(1)
    return _short(rest.split("; ", 1)[0])


def _stop(rest: str) -> Result:
    exited = _EXITED.search(rest)
    if "exit 0 but all" in rest and "batches failed" in rest:
        return "error", "every batch failed"
    if rest.startswith("the lock another zotwise run took"):
        return "stopped", "a lock another run held"
    if "usage limit" in rest or "the cap left no room" in rest:
        return "stopped", "usage limit"
    cap = _cap_why(rest)
    if cap:
        return "stopped", cap
    if exited:
        return _code(int(exited.group(1)))
    return "error", _short(rest)


def partial_why(feeds: Sequence[str]) -> str:
    """The why of a run or night where some feeds failed: the failed feeds are asked again from their own days."""
    return f"{feed_names(feeds)} failed; asked again next run"


def discovery_result(parts: Mapping[str, Any], live: bool) -> Result:
    """The discovery run from its outcome parts (discovery.outcome.run_outcome): the feeds part first, then the
    triage. A partial run (some feeds failed, the rest finished) is a good run: its result is its triage's and
    note's, and its why names the failed feeds first."""
    feeds = str(parts.get("feeds") or "")
    partial = failed_feeds(feeds) if feeds.startswith("partial: ") else []
    result, why = _discovery_result(feeds, parts, live)
    if not partial:
        return result, why
    head = partial_why(partial)
    return result, head if result == "finished" else f"{head}; {why}"


def _discovery_result(feeds: str, parts: Mapping[str, Any], live: bool) -> Result:
    triage = str(parts.get("triage") or "")
    why = str(parts.get("why") or "")
    if feeds.startswith("failed"):
        return "error", "feeds failed"
    if feeds == "stopped":
        return "stopped", "stopped before the feeds finished"
    if feeds == "running" or triage in ("not started", "not finished"):
        return ("running", "feeds running" if feeds == "running" else "triage running") if live else \
            ("stopped", "stopped before the triage record")
    if triage == "stopped":
        if not why:
            return "stopped", "stopped before the triage record"
        return "stopped", _short(f"triage: {_cap_why(why) or why}")
    if triage == "skipped":
        return "finished", _short(f"triage skipped ({why})" if why else "triage skipped")
    if triage == "done":
        return "finished", "triage done"
    return "error", _short(f"triage {triage}" if triage else "no outcome recorded")


_INTERRUPTED = re.compile(r"\binterrupted \(([^)]*)\)")
# The last line every zotwise command writes to its run log: `exit: N`.
_EXIT_LINE = re.compile(r"^exit: (\d+)$")


def exit_line(tail: Sequence[str]) -> Optional[int]:
    """The exit code a run log ends with, or None for a log from before commands wrote it (or still running)."""
    for line in reversed(tail):
        if line.strip():
            found = _EXIT_LINE.match(line.strip())
            return int(found.group(1)) if found else None
    return None


def log_result(tail: Sequence[str], record: Optional[Mapping[str, Any]], live: bool) -> Result:
    """A command's own run log (data/logs/runs/) and its run record, for a run with no job of its own (a command
    typed in a terminal). The log's `exit: N` line decides: it is the command's exit code, mapped as a job's is,
    with the log and record giving the words when they agree (a signal's name, an exception, a cap) and telling
    a refused consolidate, which also exits 1, apart as a stop. A log from before that line falls back to its own
    end: the run console writes `interrupted (SIGTERM)` on a stop and `run ended by an exception` when something
    broke, a record's own outcome or stop field says the rest, and a log with neither reads finished once its
    process is gone."""
    text = [_text(line) for line in tail]
    code = exit_line(text)
    if code is not None:
        return _with_exit(code, text, record)
    if live:
        return "running", "running"
    ended = _log_end(text)
    if ended is not None:
        return ended
    if record:
        got = _record_result(record)
        if got is not None:
            return got
    for line in reversed(text[-5:]):
        cap = _cap_why(line)
        if cap:
            return "stopped", cap
    return "finished", "finished"


def _log_end(text: Sequence[str]) -> Optional[Result]:
    """What the run console wrote when the run did not end on its own: a stop, or an exception."""
    for line in reversed(text):
        stopped = _INTERRUPTED.search(line)
        if stopped and " ERROR " in f" {line} ":
            how = stopped.group(1).split(";", 1)[0]
            return "stopped", f"stopped by {how}" if how.startswith("SIG") or how == "Ctrl-C" else "stopped"
        if "run ended by an exception" in line:
            return "error", "ended by an exception"
    return None


def _with_exit(code: int, text: Sequence[str], record: Optional[Mapping[str, Any]]) -> Result:
    got = _code(code)
    from_record = _record_result(record) if record else None
    if from_record == ("stopped", REFUSED_PARTWAY) and code == 1:
        return from_record
    ended = _log_end(text)
    if ended is not None and ended[0] == got[0]:
        return ended
    if from_record is not None and from_record[0] == got[0]:
        return from_record
    return got


def _record_result(record: Mapping[str, Any]) -> Optional[Result]:
    """From the fields a run record keeps: an ingest run's `outcome` and `error`, a summaries or equations run's
    `stopped`, a consolidate or naming run's `outcome` and `reason`."""
    if record.get("error"):
        return "error", _short(str(record["error"]))
    stopped = record.get("stopped")
    if stopped:
        text = str(stopped)
        return "stopped", "usage limit" if text.startswith("usage or rate limit") else _short(_cap_why(text) or text)
    outcome = str(record.get("outcome") or "")
    if not outcome or outcome in ("ok", "completed", "nothing to do"):
        return None
    if outcome == "refused":
        return "stopped", REFUSED_PARTWAY if record.get("type") == "consolidate" else "refused"
    if outcome == "interrupted":
        how = str(record.get("interrupted") or "")
        return "stopped", f"stopped by {how}" if how else "stopped"
    if outcome in ("stopped", "limit"):
        reason = str(record.get("reason") or outcome)
        return "stopped", _short(_cap_why(reason) or reason)
    why = record.get("reason")
    return "error", _short(f"{outcome}: {why}" if why else outcome)


def with_result(entry: Dict[str, Any], result: Result) -> Dict[str, Any]:
    entry["result"], entry["result_why"] = result
    return entry
